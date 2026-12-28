from typing import Annotated

from fastapi import APIRouter, Depends, Response

from ...core.context import Ctx, require
from ...core.errors import AppError, Forbidden, NotFound
from ...db import models as m
from . import service
from .schemas import (
    NAMES,
    CheckOut,
    ChecksIn,
    ChecksOut,
    DatabaseIn,
    DatabaseOut,
    LoadApprovalIn,
    LoadApprovalOut,
    ResultOut,
    StartIn,
    StartOut,
)

router = APIRouter(tags=["checks"])
Reader = Annotated[Ctx, Depends(require("projects:read"))]


def _environment(ctx: Ctx, project_id: str, environment_id: str) -> m.Environment:
    env = ctx.get(m.Environment, environment_id)
    if env.project_id != project_id:
        raise NotFound("Environment not found")
    return env


def _settings(ctx: Ctx, project: m.Project, env: m.Environment | None) -> ChecksOut:
    row = service.settings_of(ctx.db, project)
    checks = []
    for key, (name, description) in NAMES.items():
        ready, reason = None, ""
        if env:
            try:
                service.ensure_ready(ctx.db, project, env, None, key)
                ready = True
            except AppError as e:
                ready, reason = False, e.message
        checks.append(CheckOut(key=key, name=name, description=description, enabled=key in row.enabled, ready=ready,
                               reason=reason))
    return ChecksOut(checks=checks, share_dependencies=row.share_dependencies, load=service.load_settings(row))


@router.get("/projects/{project_id}/checks")
def get_checks(project_id: str, ctx: Reader, environment_id: str | None = None) -> ChecksOut:
    """The project's checks. With `environment_id`, also whether each one can run there, and why not."""
    project = ctx.get(m.Project, project_id)
    return _settings(ctx, project, _environment(ctx, project_id, environment_id) if environment_id else None)


@router.patch("/projects/{project_id}/checks")
def update_checks(project_id: str, body: ChecksIn, ctx: Annotated[Ctx, Depends(require("projects:write"))]) -> ChecksOut:
    """Turning on `share_dependencies` lets OmniQA send package names and versions to api.osv.dev, a third party."""
    project = ctx.get(m.Project, project_id)
    row = service.settings_of(ctx.db, project)
    if body.share_dependencies and not row.share_dependencies:
        ctx.need("security:manage")
    if body.enabled is not None:
        row.enabled = [c for c in service.CHECKS if c in body.enabled]
    if body.share_dependencies is not None:
        row.share_dependencies = body.share_dependencies
    if body.load is not None:
        row.load = body.load.model_dump(mode="json")
    ctx.db.add(row)
    ctx.audit("checks.updated", "project", project.id, project_id=project.id, enabled=row.enabled,
              share_dependencies=row.share_dependencies, load_changed=body.load is not None)
    ctx.db.flush()
    return _settings(ctx, project, None)


@router.post("/projects/{project_id}/checks/run", status_code=201)
def start_checks(project_id: str, body: StartIn, ctx: Annotated[Ctx, Depends(require("runs:execute"))]) -> StartOut:
    """Start the chosen checks now, without the rest of a test run. On production the run waits for approval."""
    from ..test_runs import service as runs

    project = ctx.get(m.Project, project_id)
    env = _environment(ctx, project_id, body.environment_id)
    for check in body.checks:
        service.ensure_ready(ctx.db, project, env, None, check)
    run = runs.create_run(ctx.db, organization_id=ctx.org_id, project_id=project_id, environment_id=env.id, kind="checks",
                          trigger="api" if ctx.principal.kind == "api_key" else "manual", config={"checks": body.checks},
                          created_by=ctx.principal.id)
    ctx.audit("run.created", "test_run", run.id, kind="checks", checks=body.checks)
    ctx.db.commit()
    runs.start_workflow(run)
    return StartOut(run_id=run.id, status=run.status, needs_approval=runs.needs_approval(run),
                    approval_reasons=run.config["approval_reasons"])


@router.get("/test-runs/{run_id}/checks")
def results(run_id: str, ctx: Reader) -> list[ResultOut]:
    run = ctx.get(m.TestRun, run_id)
    state = run.summary.get("checks") or {}
    return [ResultOut(check=c, **state[c]) for c in service.CHECKS if c in state]


# ---------------------------------------------------------------- database connection
@router.get("/environments/{environment_id}/database", response_model=DatabaseOut)
def get_database(environment_id: str, ctx: Reader):
    row = service.connection(ctx.db, ctx.get(m.Environment, environment_id).id)
    if row is None:
        raise NotFound("This environment has no database connection.")
    return row


@router.put("/environments/{environment_id}/database", response_model=DatabaseOut)
def put_database(environment_id: str, body: DatabaseIn, ctx: Annotated[Ctx, Depends(require("credentials:manage"))]):
    """Stores or replaces the connection string. It is encrypted and never returned."""
    env = ctx.get(m.Environment, environment_id)
    row = service.put_connection(ctx.db, env, body.url, body.tables, body.row_limit)
    ctx.audit("credential.stored", "database_connection", row.id, project_id=env.project_id, environment_id=env.id,
              engine=row.engine)
    return row


@router.delete("/environments/{environment_id}/database", status_code=204)
def delete_database(environment_id: str, ctx: Annotated[Ctx, Depends(require("credentials:manage"))]) -> Response:
    env = ctx.get(m.Environment, environment_id)
    row = service.connection(ctx.db, env.id)
    if row is None:
        raise NotFound("This environment has no database connection.")
    ctx.audit("credential.deleted", "database_connection", row.id, project_id=env.project_id, environment_id=env.id)
    ctx.db.delete(row)
    return Response(status_code=204)


# ---------------------------------------------------------------- load approval
def _approval(env: m.Environment, row: m.LoadApproval) -> LoadApprovalOut:
    fields = {k: getattr(row, k) for k in LoadApprovalOut.model_fields if k != "valid"}
    return LoadApprovalOut(**fields, valid=bool(env.base_url) and row.base_url == env.base_url)


@router.get("/environments/{environment_id}/load-approval")
def get_load_approval(environment_id: str, ctx: Reader) -> LoadApprovalOut:
    env = ctx.get(m.Environment, environment_id)
    row = service.approval(ctx.db, env.id)
    if row is None:
        raise NotFound("Load tests are not approved for this environment.")
    return _approval(env, row)


@router.put("/environments/{environment_id}/load-approval")
def approve_load(environment_id: str, body: LoadApprovalIn,
                 ctx: Annotated[Ctx, Depends(require("runs:approve_sensitive"))]) -> LoadApprovalOut:
    """Allow load tests up to these limits. On production every run also needs its own approval."""
    env = ctx.get(m.Environment, environment_id)
    if ctx.principal.kind != "user":
        raise Forbidden("A signed-in person has to approve load tests, not an API key.")
    if not body.authorization_confirmed:
        raise Forbidden("Confirm that you may send this much traffic to this application.", code="authorization_required")
    if not env.base_url:
        raise Forbidden("This environment has no URL to test.")
    row = service.approval(ctx.db, env.id)
    if row is None:
        row = m.LoadApproval(organization_id=ctx.org_id, environment_id=env.id)
        ctx.db.add(row)
    row.max_users, row.max_seconds = body.max_users, body.max_seconds
    row.max_requests_per_second = body.max_requests_per_second
    row.base_url, row.approved_by = env.base_url, ctx.principal.user_id
    ctx.db.flush()
    ctx.audit("load.approved", "environment", env.id, project_id=env.project_id, base_url=env.base_url,
              max_users=row.max_users, max_requests_per_second=row.max_requests_per_second, max_seconds=row.max_seconds,
              authorization_confirmed=True)
    return _approval(env, row)


@router.delete("/environments/{environment_id}/load-approval", status_code=204)
def withdraw_load(environment_id: str, ctx: Annotated[Ctx, Depends(require("runs:execute"))]) -> Response:
    """Ends the approval and stops load tests that are running. Anyone who can start runs may stop them."""
    env = ctx.get(m.Environment, environment_id)
    row = service.approval(ctx.db, env.id)
    if row is None:
        raise NotFound("Load tests are not approved for this environment.")
    stopped = service.stop_load_tests(ctx.db, env.id)
    ctx.audit("load.withdrawn", "environment", env.id, project_id=env.project_id, stopped_jobs=stopped)
    ctx.db.delete(row)
    return Response(status_code=204)
