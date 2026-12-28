from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Forbidden
from ...core.pagination import Page, PageOut, paginate
from ...db import models as m
from . import service
from .presets import PRESETS
from .schemas import (
    AnnotationIn,
    AnnotationOut,
    HypothesisIn,
    HypothesisOut,
    MissionDetail,
    MissionIn,
    MissionOut,
    PresetOut,
    ScopeOut,
)

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Runner = Annotated[Ctx, Depends(require("runs:execute"))]
_PLAIN = ("id", "project_id", "environment_id", "run_id", "objective", "mode", "strategies", "personas", "feature_ids", "max_rounds",
          "max_scenarios", "status", "stop_reason", "created_by", "created_at")


def _fields(row: m.Mission, run: m.TestRun | None) -> dict[str, Any]:
    from ..test_runs.service import needs_approval

    waiting = bool(run and run.status == "queued" and needs_approval(run))
    return {k: getattr(row, k) for k in _PLAIN} | {
        "run_status": run.status if run else None, "needs_approval": waiting,
        "approval_reasons": run.config.get("approval_reasons") or [] if waiting else [], "outcomes": row.summary.get("outcomes") or {}}


def _run_of(ctx: Ctx, row: m.Mission) -> m.TestRun | None:
    return ctx.db.scalar(select(m.TestRun).where(m.TestRun.id == row.run_id, m.TestRun.organization_id == ctx.org_id)) if row.run_id else None


def _out(ctx: Ctx, row: m.Mission) -> MissionOut:
    return MissionOut(**_fields(row, _run_of(ctx, row)))


def _hypothesis(h: m.MissionHypothesis, e: m.ScenarioExecution | None) -> HypothesisOut:
    plain = ("id", "round", "text", "basis", "technique", "subject", "author", "scenario_id", "priority", "outcome", "finding_id", "created_at")
    return HypothesisOut(**{k: getattr(h, k) for k in plain}, execution_id=e.id if e else None, explanation=service.explain(h, e))


@router.get("/mission-objectives")
def presets(ctx: Reader) -> list[PresetOut]:
    """Ready-made objectives."""
    return [PresetOut(**{k: v for k, v in p.items() if k != "words"}) for p in PRESETS]


@router.post("/projects/{project_id}/missions", status_code=201)
def create(project_id: str, body: MissionIn, ctx: Runner,
           idempotency_key: Annotated[str | None, Header(max_length=70)] = None) -> MissionOut:
    """Create a mission and start it. On production, or with destructive tests, it waits for approval like any other run."""
    from ..test_runs.service import start_workflow

    ctx.get(m.Project, project_id)
    if body.config.allow_security_active and not ctx.permissions & {"security:manage", "runs:approve_sensitive"}:
        raise Forbidden("Missing permission security:manage")
    row, run, new = service.create(
        ctx.db, organization_id=ctx.org_id, project_id=project_id, environment_id=body.environment_id, objective=body.objective, preset=body.preset,
        mode=body.mode, strategies=list(dict.fromkeys(body.strategies)), personas=list(dict.fromkeys(str(p) for p in body.personas)),
        feature_ids=body.feature_ids, max_rounds=body.max_rounds, max_scenarios=body.max_scenarios,
        config=body.config.model_dump(mode="json", exclude_none=True), repository_id=body.repository_id, commit_sha=body.commit_sha,
        branch=body.branch, trigger="api" if ctx.principal.kind == "api_key" else "manual", created_by=ctx.principal.id,
        author_id=ctx.principal.user_id, idempotency_key=f"mission:{idempotency_key}" if idempotency_key else None)
    if new:
        ctx.audit("mission.created", "mission", row.id, run_id=run.id, mode=row.mode)
    ctx.db.commit()
    start_workflow(run)
    return _out(ctx, row)


@router.get("/projects/{project_id}/missions")
def list_missions(project_id: str, ctx: Reader, page: Page, status: str | None = None) -> PageOut[MissionOut]:
    ctx.get(m.Project, project_id)
    stmt = select(m.Mission).where(m.Mission.organization_id == ctx.org_id, m.Mission.project_id == project_id)
    if status:
        stmt = stmt.where(m.Mission.status == status)
    return paginate(ctx.db, stmt, m.Mission, page, lambda row: _out(ctx, row))


@router.get("/missions/{mission_id}")
def get_mission(mission_id: str, ctx: Reader) -> MissionDetail:
    row = ctx.get(m.Mission, mission_id)
    H, E, A = m.MissionHypothesis, m.ScenarioExecution, m.Annotation
    ran = {e.scenario_id: e for e in ctx.db.scalars(select(E).where(E.run_id == row.run_id, E.purpose == "test").order_by(E.id.desc()))} \
        if row.run_id else {}
    ideas = ctx.db.scalars(select(H).where(H.mission_id == row.id).order_by(H.round, H.priority.desc(), H.id))
    notes = ctx.db.scalars(select(A).where(A.mission_id == row.id).order_by(A.id))
    rounds = {n: {k: v for k, v in r.items() if k != "versions"} | {"scenarios": len(r["versions"])}
              for n, r in (row.summary.get("rounds") or {}).items()}
    return MissionDetail(
        **_fields(row, _run_of(ctx, row)), scope=ScopeOut(**row.summary.get("scope") or {}), coverage=row.summary.get("coverage") or {},
        rounds=rounds, hypotheses=[_hypothesis(h, ran.get(h.scenario_id) if h.scenario_id else None) for h in ideas],
        annotations=[AnnotationOut.model_validate(n) for n in notes])


@router.post("/missions/{mission_id}/stop")
def stop(mission_id: str, ctx: Runner) -> MissionOut:
    """No further idea is tried. What was found is still checked. To end everything at once, cancel the run."""
    row = ctx.get(m.Mission, mission_id)
    service.stop(ctx.db, row)
    ctx.audit("mission.stopped", "mission", row.id)
    ctx.db.flush()
    return _out(ctx, row)


@router.post("/missions/{mission_id}/annotations", status_code=201)
def annotate(mission_id: str, body: AnnotationIn, ctx: Annotated[Ctx, Depends(require("findings:write"))]) -> AnnotationOut:
    row = ctx.get(m.Mission, mission_id)
    note = service.annotate(ctx.db, row, kind=body.kind, text=body.text, feature_id=body.feature_id, finding_id=body.finding_id,
                            author_id=ctx.principal.user_id)
    ctx.audit("mission.annotated", "mission", row.id, annotation_id=note.id, kind=note.kind)
    return AnnotationOut.model_validate(note)


@router.post("/missions/{mission_id}/hypotheses", status_code=201)
def add_hypothesis(mission_id: str, body: HypothesisIn, ctx: Runner) -> HypothesisOut:
    """An idea of a person. The next round looks for a test for it, first of all in guided mode."""
    row = ctx.get(m.Mission, mission_id)
    h = service.add_hypothesis(ctx.db, row, text=body.text, feature_id=body.feature_id)
    ctx.audit("mission.hypothesis_added", "mission", row.id, hypothesis_id=h.id)
    return _hypothesis(h, None)
