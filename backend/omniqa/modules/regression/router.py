from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...db.models import Project, RegressionResult, Scenario, TestRun
from . import service

router = APIRouter()


class ScenarioRef(BaseModel):
    id: str
    title: str


class RegressionOut(BaseModel):
    run_id: str
    baseline_run_id: str | None
    newly_failing: list[ScenarioRef]
    newly_passing: list[ScenarioRef]
    still_failing: list[ScenarioRef]


class ImpactIn(BaseModel):
    changed_files: list[str] = Field(min_length=1, max_length=5000)


class ImpactOut(BaseModel):
    scenarios: list[ScenarioRef]
    total: int = Field(description="All active scenarios of the project")


def _refs(ctx: Ctx, ids: list[str]) -> list[ScenarioRef]:
    rows = ctx.db.execute(select(Scenario.id, Scenario.title).where(Scenario.id.in_(ids)).order_by(Scenario.priority, Scenario.id))
    return [ScenarioRef(id=i, title=t) for i, t in rows]


@router.get("/test-runs/{run_id}/regression")
def run_regression(run_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> RegressionOut | None:
    """null when there was no earlier run to compare with."""
    run = ctx.get(TestRun, run_id)
    r = ctx.db.scalar(select(RegressionResult).where(RegressionResult.run_id == run.id))
    return r and RegressionOut(run_id=run.id, baseline_run_id=r.baseline_run_id, newly_failing=_refs(ctx, r.newly_failing),
                               newly_passing=_refs(ctx, r.newly_passing), still_failing=_refs(ctx, r.still_failing))


@router.post("/projects/{project_id}/impact")
def impact(project_id: str, body: ImpactIn, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> ImpactOut:
    """Which scenarios a change to these files should run."""
    ctx.get(Project, project_id)
    ids = service.select_scenarios(ctx.db, project_id, body.changed_files)
    total = len(list(ctx.db.scalars(select(Scenario.id).where(Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"])))))
    return ImpactOut(scenarios=_refs(ctx, ids), total=total)
