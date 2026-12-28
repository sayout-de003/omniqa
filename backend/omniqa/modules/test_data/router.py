from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db import models as m
from . import service
from .schemas import (
    AppliedOut,
    ApplySteps,
    Content,
    DatasetCreate,
    DatasetDetail,
    DatasetOut,
    Kind,
    NewVersion,
    Preview,
    PreviewOut,
    ResetHookIn,
    ResetHookOut,
    UsedBy,
    VersionOut,
)

router = APIRouter()


def _detail(ctx: Ctx, d: m.TestDataset) -> DatasetDetail:
    v = service.current(ctx.db, d)
    content = Content.model_validate(v.content)
    return DatasetDetail(**DatasetOut.model_validate(d).model_dump(), content=content, seed=v.seed,
                         rows=service.rows(d.kind, d.name, content, v.seed), used_by=[UsedBy(id=i, title=t) for i, t in service.used_by(ctx.db, d)])


@router.get("/projects/{project_id}/test-data", response_model=PageOut[DatasetOut])
def list_test_data(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))], kind: Kind | None = None):
    project = ctx.get(m.Project, project_id)
    stmt = select(m.TestDataset).where(m.TestDataset.project_id == project.id)
    return paginate(ctx.db, stmt.where(m.TestDataset.kind == kind) if kind else stmt, m.TestDataset, page, DatasetOut.model_validate)


@router.post("/projects/{project_id}/test-data", status_code=201)
def create_test_data(project_id: str, body: DatasetCreate, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> DatasetDetail:
    project = ctx.get(m.Project, project_id)
    if ctx.db.scalar(select(m.TestDataset.id).where(m.TestDataset.project_id == project.id, m.TestDataset.name == body.name)):
        raise Conflict("Test data with this name already exists")
    d = m.TestDataset(organization_id=ctx.org_id, project_id=project.id, kind=body.kind, name=body.name, description=body.description,
                      role=body.role, current_version=1)
    ctx.db.add(d)
    ctx.db.flush()
    service.save(ctx.db, d, body.content, body.seed, ctx.principal.id)
    ctx.audit("test_data.create", "test_dataset", d.id, project_id=project.id, kind=d.kind, name=d.name)
    return _detail(ctx, d)


@router.post("/projects/{project_id}/test-data/preview")
def preview(project_id: str, body: Preview, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> PreviewOut:
    """The values that this content would give. Nothing is stored."""
    ctx.get(m.Project, project_id)
    return PreviewOut(rows=service.validate(body.kind, body.name, body.content, body.seed))


@router.get("/test-data/{dataset_id}")
def get_test_data(dataset_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> DatasetDetail:
    return _detail(ctx, ctx.get(m.TestDataset, dataset_id))


@router.get("/test-data/{dataset_id}/versions")
def list_versions(dataset_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> list[VersionOut]:
    d = ctx.get(m.TestDataset, dataset_id)
    V = m.TestDatasetVersion
    return [VersionOut.model_validate(v) for v in ctx.db.scalars(select(V).where(V.dataset_id == d.id).order_by(V.version.desc()).limit(200))]


@router.post("/test-data/{dataset_id}/versions", status_code=201)
def add_version(dataset_id: str, body: NewVersion, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> DatasetDetail:
    d = ctx.get(m.TestDataset, dataset_id)
    if body.expected_version is not None and body.expected_version != d.current_version:
        raise Conflict("Someone else changed this test data. Reload it and try again.", code="stale_version",
                       details={"current_version": d.current_version})
    d.current_version += 1
    if body.description is not None:
        d.description = body.description
    service.save(ctx.db, d, body.content, body.seed, ctx.principal.id)
    ctx.audit("test_data.update", "test_dataset", d.id, project_id=d.project_id, version=d.current_version)
    return _detail(ctx, d)


@router.delete("/test-data/{dataset_id}", status_code=204)
def delete_test_data(dataset_id: str, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]):
    d = ctx.get(m.TestDataset, dataset_id)
    if users := service.used_by(ctx.db, d):
        raise Conflict(f"{len(users)} scenarios use this test data", code="in_use", details=[{"id": i, "title": t} for i, t in users[:20]])
    ctx.audit("test_data.delete", "test_dataset", d.id, project_id=d.project_id, name=d.name)
    ctx.db.delete(d)


@router.post("/scenarios/{scenario_id}/test-data-steps")
def apply_steps(scenario_id: str, body: ApplySteps, ctx: Annotated[Ctx, Depends(require("scenarios:write"))]) -> AppliedOut:
    """Copies setup or teardown steps into a new version of the scenario. Apply them again after changing them."""
    s, d = ctx.get(m.Scenario, scenario_id), ctx.get(m.TestDataset, body.dataset_id)
    if s.project_id != d.project_id:
        raise NotFound("Test data not found")
    if body.expected_version is not None and body.expected_version != s.current_version:
        raise Conflict("Someone else changed this scenario. Reload it and try again.", code="stale_version",
                       details={"current_version": s.current_version})
    replaced = service.apply_steps(ctx.db, s, d, ctx.principal.id)
    ctx.audit("scenario.steps_applied", "scenario", s.id, dataset_id=d.id, version=s.current_version)
    return AppliedOut(scenario_id=s.id, version=s.current_version, state=s.state, replaced=replaced)


# ---------------------------------------------------------------- reset hook
def _hook(ctx: Ctx, environment_id: str) -> tuple[m.Environment, m.ResetHook | None]:
    env = ctx.get(m.Environment, environment_id)
    return env, ctx.db.scalar(select(m.ResetHook).where(m.ResetHook.environment_id == env.id))


def _existing(ctx: Ctx, environment_id: str) -> tuple[m.Environment, m.ResetHook]:
    env, hook = _hook(ctx, environment_id)
    if hook is None:
        raise NotFound("This environment has no reset hook")
    return env, hook


def _hook_out(ctx: Ctx, hook: m.ResetHook) -> ResetHookOut:
    status, detail = service.hook_status(ctx.db, hook)
    return ResetHookOut(url=hook.url, method=hook.method, body=hook.body, auth_role=hook.auth_role, approved_by=hook.approved_by,
                        approved_at=hook.approved_at, last_job_id=hook.last_job_id, last_status=status, last_detail=detail)


@router.get("/environments/{environment_id}/reset-hook")
def get_reset_hook(environment_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> ResetHookOut | None:
    _, hook = _hook(ctx, environment_id)
    return hook and _hook_out(ctx, hook)


@router.put("/environments/{environment_id}/reset-hook")
def put_reset_hook(environment_id: str, body: ResetHookIn, ctx: Annotated[Ctx, Depends(require("environments:manage"))]) -> ResetHookOut:
    """Every change needs a new approval."""
    env, hook = _hook(ctx, environment_id)
    url = service.check_hook(env, body.url)
    service.refuse.check({"url": url, "body": body.body}, "Reset hook")
    if body.auth_role and not ctx.db.scalar(select(m.TestAccount.id).where(m.TestAccount.environment_id == env.id, m.TestAccount.role == body.auth_role)):
        raise NotFound(f"No test account is stored for the role '{body.auth_role}'")
    if hook is None:
        hook = m.ResetHook(organization_id=ctx.org_id, environment_id=env.id)
        ctx.db.add(hook)
    hook.url, hook.method, hook.body, hook.auth_role = url, body.method, body.body, body.auth_role
    hook.approved_by = hook.approved_at = None
    ctx.db.flush()
    ctx.audit("environment.reset_hook_set", "environment", env.id, project_id=env.project_id, url=url, method=body.method)
    return _hook_out(ctx, hook)


@router.delete("/environments/{environment_id}/reset-hook", status_code=204)
def delete_reset_hook(environment_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    env, hook = _existing(ctx, environment_id)
    ctx.audit("environment.reset_hook_removed", "environment", env.id, project_id=env.project_id)
    ctx.db.delete(hook)


@router.post("/environments/{environment_id}/reset-hook/approve")
def approve_reset_hook(environment_id: str, ctx: Annotated[Ctx, Depends(require("runs:approve_sensitive"))]) -> ResetHookOut:
    env, hook = _existing(ctx, environment_id)
    service.check_hook(env, hook.url)
    hook.approved_by, hook.approved_at = ctx.principal.user_id, m.now()
    ctx.audit("environment.reset_hook_approved", "environment", env.id, project_id=env.project_id, url=hook.url, method=hook.method)
    ctx.db.flush()
    return _hook_out(ctx, hook)


@router.post("/environments/{environment_id}/reset", status_code=202)
def reset_environment(environment_id: str, ctx: Annotated[Ctx, Depends(require("runs:execute"))]) -> ResetHookOut:
    env, hook = _existing(ctx, environment_id)
    job = service.run_hook(ctx.db, env, hook)
    ctx.audit("environment.reset", "environment", env.id, project_id=env.project_id, job_id=job.id)
    return _hook_out(ctx, hook)
