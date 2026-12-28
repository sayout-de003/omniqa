from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.scenario import Target
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict
from ...core.pagination import Page, PageOut, paginate
from ...db.models import MaintenanceSuggestion, OwnershipRules, Project, RegressionResult, Scenario, TestRun
from . import maintenance, ownership, service

router = APIRouter()


class ScenarioRef(BaseModel):
    id: str
    title: str
    owners: list[str] = []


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


def _refs(ctx: Ctx, project_id: str, ids: list[str]) -> list[ScenarioRef]:
    rows = ctx.db.execute(select(Scenario.id, Scenario.title).where(Scenario.id.in_(ids)).order_by(Scenario.priority, Scenario.id))
    owners = ownership.resolve(ctx.db, project_id, ids) if ids else {}
    return [ScenarioRef(id=i, title=t, owners=owners[i].owners if i in owners else []) for i, t in rows]


@router.get("/test-runs/{run_id}/regression")
def run_regression(run_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> RegressionOut | None:
    """null when there was no earlier run to compare with."""
    run = ctx.get(TestRun, run_id)
    r = ctx.db.scalar(select(RegressionResult).where(RegressionResult.run_id == run.id))
    return r and RegressionOut(run_id=run.id, baseline_run_id=r.baseline_run_id, newly_failing=_refs(ctx, run.project_id, r.newly_failing),
                               newly_passing=_refs(ctx, run.project_id, r.newly_passing), still_failing=_refs(ctx, run.project_id, r.still_failing))


@router.post("/projects/{project_id}/impact")
def impact(project_id: str, body: ImpactIn, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> ImpactOut:
    """Which scenarios a change to these files should run."""
    ctx.get(Project, project_id)
    ids = service.select_scenarios(ctx.db, project_id, body.changed_files)
    total = len(list(ctx.db.scalars(select(Scenario.id).where(Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"])))))
    return ImpactOut(scenarios=_refs(ctx, project_id, ids), total=total)


# ---------------------------------------------------------------- maintenance
Status = Literal["pending", "approved", "rejected", "outdated"]


class SuggestionOut(BaseModel):
    id: str
    scenario: ScenarioRef
    scenario_version: int
    step_index: int
    run_id: str | None
    blocked_runs: int = Field(description="Runs in a row that could not find the element")
    page_route: str
    old_target: Target
    new_target: Target | None = Field(description="null when no single element is similar enough")
    score: float = Field(description="Similarity from 0 to 1")
    reason: str
    status: Status
    decided_by: str | None
    created_at: datetime


class ApproveSuggestion(BaseModel):
    target: Target | None = Field(None, description="Your own locator instead of the proposed one")


def _suggestion(ctx: Ctx, r: MaintenanceSuggestion) -> SuggestionOut:
    s = ctx.db.get(Scenario, r.scenario_id)
    return SuggestionOut(
        id=r.id, scenario=ScenarioRef(id=s.id, title=s.title), scenario_version=r.scenario_version, step_index=r.step_index, run_id=r.run_id,
        blocked_runs=r.blocked_runs, page_route=r.page_route, old_target=r.old_target, new_target=r.new_target, score=r.score, reason=r.reason,
        status="outdated" if maintenance.outdated(r, s) else r.status, decided_by=r.decided_by, created_at=r.created_at)


@router.get("/projects/{project_id}/maintenance-suggestions", response_model=PageOut[SuggestionOut])
def list_suggestions(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))], status: Status | None = None):
    project = ctx.get(Project, project_id)
    S = MaintenanceSuggestion
    stmt = select(S).join(Scenario, Scenario.id == S.scenario_id).where(S.project_id == project.id)
    current = S.scenario_version == Scenario.current_version
    if status == "outdated":
        stmt = stmt.where(S.status == "pending", ~current)
    elif status:
        stmt = stmt.where(S.status == status, *([current] if status == "pending" else []))
    return paginate(ctx.db, stmt, S, page, lambda r: _suggestion(ctx, r))


@router.post("/test-runs/{run_id}/maintenance-suggestions")
def suggest_again(run_id: str, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> list[SuggestionOut]:
    """Looks again, for example after a new discovery. Every finished run does this by itself."""
    run = ctx.get(TestRun, run_id)
    ids = maintenance.suggest(ctx.db, run.id)
    ctx.audit("maintenance.suggest", "test_run", run.id, project_id=run.project_id, suggestions=len(ids))
    return [_suggestion(ctx, ctx.db.get(MaintenanceSuggestion, i)) for i in ids]


@router.post("/maintenance-suggestions/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: str, body: ApproveSuggestion, ctx: Annotated[Ctx, Depends(require("scenarios:approve"))]) -> SuggestionOut:
    r = ctx.get(MaintenanceSuggestion, suggestion_id)
    maintenance.approve(ctx.db, r, body.target, ctx.principal.user_id, ctx.principal.id)
    ctx.audit("maintenance.approve", "scenario", r.scenario_id, suggestion_id=r.id, step_index=r.step_index, target=r.new_target)
    return _suggestion(ctx, r)


@router.post("/maintenance-suggestions/{suggestion_id}/reject")
def reject_suggestion(suggestion_id: str, ctx: Annotated[Ctx, Depends(require("scenarios:approve"))]) -> SuggestionOut:
    r = ctx.get(MaintenanceSuggestion, suggestion_id)
    if r.status != "pending":
        raise Conflict(f"This suggestion is already {r.status}")
    r.status, r.decided_by = "rejected", ctx.principal.user_id
    ctx.audit("maintenance.reject", "scenario", r.scenario_id, suggestion_id=r.id)
    ctx.db.flush()
    return _suggestion(ctx, r)


# ---------------------------------------------------------------- ownership
class RulesIn(BaseModel):
    text: str = Field(max_length=50_000, description="Lines of `pattern owner...`. Patterns are file paths, feature:KEY or route:/PATH")


class RulesOut(BaseModel):
    text: str
    rules: int


class OwnedScenario(ScenarioRef):
    source: Literal["scenario", "rule", "none"]
    line: int | None = Field(description="Line of the rule that decided")


@router.get("/projects/{project_id}/ownership-rules")
def get_rules(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> RulesOut:
    text = ownership.rules_of(ctx.db, ctx.get(Project, project_id).id)
    return RulesOut(text=text, rules=len(ownership.parse(text)))


@router.put("/projects/{project_id}/ownership-rules")
def put_rules(project_id: str, body: RulesIn, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> RulesOut:
    project = ctx.get(Project, project_id)
    rules = ownership.parse(body.text)
    row = ctx.db.scalar(select(OwnershipRules).where(OwnershipRules.project_id == project.id))
    if row is None:
        row = OwnershipRules(organization_id=ctx.org_id, project_id=project.id)
        ctx.db.add(row)
    row.text = body.text
    ctx.audit("ownership.rules_set", "project", project.id, project_id=project.id, rules=len(rules))
    return RulesOut(text=body.text, rules=len(rules))


@router.get("/projects/{project_id}/ownership", response_model=PageOut[OwnedScenario])
def list_ownership(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    """Every active scenario with its owners."""
    project = ctx.get(Project, project_id)
    stmt = select(Scenario).where(Scenario.project_id == project.id, Scenario.state != "archived")
    out = paginate(ctx.db, stmt, Scenario, page, lambda s: s)
    found = ownership.resolve(ctx.db, project.id, [s.id for s in out["items"]])
    return out | {"items": [OwnedScenario(id=s.id, title=s.title, owners=found[s.id].owners, source=found[s.id].source, line=found[s.id].line)
                            for s in out["items"]]}
