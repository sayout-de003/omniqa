from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import Severity, TestCategory
from omniqa_contracts.scenario import ScenarioSpec
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, Invalid, NotFound
from ...core.pagination import Page, paginate
from ...db.models import (
    EvidenceAsset,
    Feature,
    Membership,
    Project,
    Scenario,
    ScenarioExecution,
    ScenarioVersion,
    TestRun,
)
from . import service

router = APIRouter()


class ScenarioOut(BaseModel):
    id: str
    project_id: str
    feature_id: str | None
    key: str
    title: str
    category: str
    risk: str
    priority: int
    adapter: str
    origin: str
    state: str
    quarantined: bool
    current_version: int
    owner_id: str | None
    created_at: datetime
    updated_at: datetime


class ScenarioList(BaseModel):
    items: list[ScenarioOut]
    next_cursor: str | None


class VersionOut(BaseModel):
    id: str
    version: int
    author: str
    created_at: datetime
    spec: ScenarioSpec


class ExecutionOut(BaseModel):
    id: str
    run_id: str
    scenario_version_id: str
    purpose: str
    attempt: int
    status: str
    flaky: bool
    failure_classification: str | None
    summary: str = Field("", description="What happened, for example the step that blocked it and why")
    started_at: datetime | None
    finished_at: datetime | None


class ScenarioDetail(ScenarioOut):
    spec: ScenarioSpec


class ScenarioCreate(BaseModel):
    spec: ScenarioSpec
    feature_id: str | None = None
    by_agent: bool = Field(False, description="An AI agent wrote it. Its expectations are assumptions, so a failure alone confirms no defect")


class ScenarioPatch(BaseModel):
    spec: ScenarioSpec | None = None
    expected_version: int | None = Field(None, description="Rejects the edit if someone else has saved a newer version")
    feature_id: str | None = None
    owner_id: str | None = None
    state: Literal["draft", "disabled"] | None = None
    quarantined: bool | None = None


class BulkAction(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    action: Literal["approve", "archive", "disable", "enable", "quarantine", "unquarantine"]


class BulkResult(BaseModel):
    changed: int


class GenerateBody(BaseModel):
    run_id: str | None = Field(None, description="Discovery to use. The latest one when absent")
    use_llm: bool = True


class GenerateResult(BaseModel):
    run_id: str
    scenario_ids: list[str]


class ImportBody(BaseModel):
    document: dict[str, Any] = Field(description="The parsed JSON of a Postman collection (v2) or a HAR recording")
    format: Literal["auto", "postman", "har"] = "auto"
    role: str | None = Field(None, max_length=60, description="Test account for requests that need a signed-in user")
    variables: dict[str, str] = Field({}, max_length=200, description="Values for Postman variables, such as baseUrl")


class SkippedRequest(BaseModel):
    name: str
    reason: str


class ImportResult(BaseModel):
    scenario_ids: list[str]
    unchanged: int = Field(description="Requests whose scenario exists already")
    skipped: list[SkippedRequest]


_APPROVAL = {"approve", "quarantine", "unquarantine"}


def _out(s: Scenario) -> ScenarioOut:
    return ScenarioOut(**service.serialize(s))


def _detail(ctx: Ctx, s: Scenario) -> ScenarioDetail:
    return ScenarioDetail(**service.serialize(s), spec=ScenarioSpec.model_validate(service.current(ctx.db, s).spec))


def _check_feature(ctx: Ctx, project_id: str, feature_id: str | None) -> None:
    if feature_id and ctx.get(Feature, feature_id).project_id != project_id:
        raise NotFound("Feature not found")


def _apply(s: Scenario, action: str) -> None:
    if action == "approve" and s.state == "archived":
        raise Conflict("Restore the scenario before approving it")
    if action in ("quarantine", "unquarantine"):
        s.quarantined = action == "quarantine"
    else:
        s.state = {"approve": "approved", "archive": "archived", "disable": "disabled", "enable": "draft"}[action]


@router.post("/projects/{project_id}/scenarios/generate")
def generate(project_id: str, body: GenerateBody, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> GenerateResult:
    """Generate again from a finished discovery, without opening the application."""
    ctx.get(Project, project_id)
    if body.run_id:
        run = ctx.get(TestRun, body.run_id)
        if run.project_id != project_id:
            raise NotFound("Run not found")
    else:
        run = ctx.db.scalar(select(TestRun).join(EvidenceAsset, EvidenceAsset.run_id == TestRun.id).where(
            TestRun.project_id == project_id, TestRun.organization_id == ctx.org_id, EvidenceAsset.type == "discovery_bundle",
        ).order_by(TestRun.id.desc()).limit(1))
        if run is None:
            raise Conflict("Run a discovery first", code="discovery_required")
    if not body.use_llm:
        run.config = {**run.config, "use_llm": False}
    ids = service.generate_for_run(ctx.db, run.id)
    ctx.audit("scenario.generate", "project", project_id, run_id=run.id, count=len(ids))
    return GenerateResult(run_id=run.id, scenario_ids=ids)


@router.post("/projects/{project_id}/scenarios/import", status_code=201)
def import_collection(project_id: str, body: ImportBody, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> ImportResult:
    """Sign-in headers, cookies and keys in the file are not stored."""
    ctx.get(Project, project_id)
    ids, found = service.import_collection(ctx.db, organization_id=ctx.org_id, project_id=project_id, document=body.document, form=body.format,
                                           role=body.role, variables=body.variables)
    ctx.audit("scenario.import", "project", project_id, count=len(ids), skipped=len(found.skipped))
    return ImportResult(scenario_ids=ids, unchanged=len(found.specs) - len(ids),
                        skipped=[SkippedRequest(name=n, reason=r) for n, r in found.skipped])


@router.get("/projects/{project_id}/scenarios", response_model=ScenarioList)
def list_scenarios(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                   state: Literal["draft", "approved", "disabled", "archived"] | None = None, category: TestCategory | None = None,
                   risk: Severity | None = None, feature_id: str | None = None, origin: str | None = None, priority: int | None = None,
                   q: str | None = None):
    ctx.get(Project, project_id)
    stmt = select(Scenario).where(Scenario.project_id == project_id, Scenario.organization_id == ctx.org_id)
    stmt = stmt.where(Scenario.state == state) if state else stmt.where(Scenario.state != "archived")
    for column, value in ((Scenario.category, category), (Scenario.risk, risk), (Scenario.feature_id, feature_id),
                          (Scenario.origin, origin), (Scenario.priority, priority)):
        if value is not None:
            stmt = stmt.where(column == value)
    if q:
        stmt = stmt.where(Scenario.title.icontains(q, autoescape=True))
    return paginate(ctx.db, stmt, Scenario, page, _out)


@router.post("/projects/{project_id}/scenarios", status_code=201)
def create_scenario(project_id: str, body: ScenarioCreate, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> ScenarioDetail:
    ctx.get(Project, project_id)
    _check_feature(ctx, project_id, body.feature_id)
    s = service.create(ctx.db, organization_id=ctx.org_id, project_id=project_id, feature_id=body.feature_id,
                       spec=service.assumed(body.spec) if body.by_agent else body.spec, origin="llm" if body.by_agent else "manual",
                       author="llm" if body.by_agent else ctx.principal.id)
    ctx.audit("scenario.create", "scenario", s.id, key=s.key, by_agent=body.by_agent)
    return _detail(ctx, s)


@router.post("/projects/{project_id}/scenarios/bulk")
def bulk(project_id: str, body: BulkAction, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> BulkResult:
    if body.action in _APPROVAL:
        ctx.need("scenarios:approve")
    ids = set(body.ids)
    rows = list(ctx.db.scalars(select(Scenario).where(
        Scenario.id.in_(ids), Scenario.project_id == project_id, Scenario.organization_id == ctx.org_id)))
    if len(rows) != len(ids):  # all or nothing
        raise NotFound("Some of these scenarios were not found")
    for s in rows:
        _apply(s, body.action)
    ctx.audit(f"scenario.bulk_{body.action}", "project", project_id, ids=sorted(ids))
    return BulkResult(changed=len(rows))


@router.get("/scenarios/{scenario_id}")
def get_scenario(scenario_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> ScenarioDetail:
    return _detail(ctx, ctx.get(Scenario, scenario_id))


@router.get("/scenarios/{scenario_id}/versions")
def versions(scenario_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> list[VersionOut]:
    s = ctx.get(Scenario, scenario_id)
    rows = ctx.db.scalars(select(ScenarioVersion).where(ScenarioVersion.scenario_id == s.id).order_by(ScenarioVersion.version.desc()).limit(200))
    return [VersionOut.model_validate(v, from_attributes=True) for v in rows]


@router.get("/scenarios/{scenario_id}/executions", response_model=dict[str, Any])
def executions(scenario_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    s = ctx.get(Scenario, scenario_id)
    return paginate(ctx.db, select(ScenarioExecution).where(ScenarioExecution.scenario_id == s.id), ScenarioExecution, page,
                    lambda e: ExecutionOut.model_validate(e, from_attributes=True).model_copy(
                        update={"summary": (e.result or {}).get("summary") or ""}))


@router.patch("/scenarios/{scenario_id}")
def update_scenario(scenario_id: str, body: ScenarioPatch, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> ScenarioDetail:
    s = ctx.get(Scenario, scenario_id)
    sent = body.model_fields_set
    if body.expected_version is not None and body.expected_version != s.current_version:
        raise Conflict("Someone else changed this scenario. Reload it and try again.", code="stale_version",
                       details={"current_version": s.current_version})
    if body.spec:
        if s.state == "archived":
            raise Conflict("Restore the scenario before editing it")
        if body.spec.key != s.key:
            raise Invalid("The key of a scenario cannot change")
        service.add_version(ctx.db, s, body.spec, ctx.principal.id)
        s.state = "draft" if s.state == "approved" else s.state  # approval was for the earlier steps
    if "feature_id" in sent:
        _check_feature(ctx, s.project_id, body.feature_id)
        s.feature_id = body.feature_id
    if "owner_id" in sent:
        if body.owner_id and not ctx.db.scalar(select(Membership.id).where(
                Membership.user_id == body.owner_id, Membership.organization_id == ctx.org_id)):
            raise NotFound("Member not found")
        s.owner_id = body.owner_id
    if body.state:
        s.state = body.state
    if body.quarantined is not None and body.quarantined != s.quarantined:
        ctx.need("scenarios:approve")
        s.quarantined = body.quarantined
    ctx.audit("scenario.update", "scenario", s.id, fields=sorted(sent), version=s.current_version)
    ctx.db.flush()
    return _detail(ctx, s)


@router.post("/scenarios/{scenario_id}/approve")
def approve(scenario_id: str, ctx: Annotated[Ctx, Depends(require("scenarios:approve"))]) -> ScenarioOut:
    s = ctx.get(Scenario, scenario_id)
    _apply(s, "approve")
    ctx.audit("scenario.approve", "scenario", s.id, version=s.current_version)
    ctx.db.flush()
    return _out(s)


@router.post("/scenarios/{scenario_id}/archive")
def archive(scenario_id: str, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> ScenarioOut:
    s = ctx.get(Scenario, scenario_id)
    _apply(s, "archive")
    ctx.audit("scenario.archive", "scenario", s.id)
    ctx.db.flush()
    return _out(s)
