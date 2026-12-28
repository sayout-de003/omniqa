from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from omniqa_contracts.enums import Operation
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, Invalid, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Application, Environment, MobileBuild, Project
from ..evidence.service import MAX_BYTES
from . import service
from .schemas import BuildOut, MobileSettingsIn, MobileSettingsOut

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]


@router.post("/projects/{project_id}/mobile/builds", response_model=BuildOut, status_code=201,
             responses={200: {"description": "This file was uploaded before"}})
def upload_build(project_id: str, ctx: Annotated[Ctx, Depends(require("runs:execute"))], response: Response,
                 application_id: Annotated[str, Form()], file: Annotated[UploadFile, File()]):
    """An APK, or a zipped .app for the iOS simulator. At most 200 MB. The content decides the type, not the name."""
    project, app = ctx.get(Project, project_id), ctx.get(Application, application_id)
    if app.project_id != project.id:
        raise NotFound("Application not found")
    row, new = service.add_build(ctx.db, app, data=file.file.read(MAX_BYTES + 1), file_name=file.filename or "",
                                 uploaded_by=ctx.principal.id)
    if new:
        ctx.audit("mobile_build.uploaded", "mobile_build", row.id, project_id=project.id, app_id=row.app_id,
                  version=row.version_name, sha256=row.sha256)
    else:
        response.status_code = 200
    return row


@router.get("/projects/{project_id}/mobile/builds", response_model=PageOut[BuildOut])
def list_builds(project_id: str, page: Page, ctx: Reader, application_id: str | None = None):
    stmt = select(MobileBuild).where(MobileBuild.project_id == ctx.get(Project, project_id).id)
    if application_id:
        stmt = stmt.where(MobileBuild.application_id == application_id)
    return paginate(ctx.db, stmt, MobileBuild, page, BuildOut.model_validate)


@router.get("/mobile/builds/{build_id}", response_model=BuildOut)
def get_build(build_id: str, ctx: Reader):
    return ctx.get(MobileBuild, build_id)


@router.delete("/mobile/builds/{build_id}", status_code=204)
def delete_build(build_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(MobileBuild, build_id)
    ctx.audit("mobile_build.deleted", "mobile_build", row.id, project_id=row.project_id, app_id=row.app_id,
              version=row.version_name)
    service.delete_build(ctx.db, row)


def _settings(ctx: Ctx, env: Environment) -> MobileSettingsOut:
    platform = service.platform_of(ctx.db, env)
    if platform is None:
        raise Invalid("This is not an Android or iOS environment. Choose a mobile application for it first.")
    row, target, problem = service.settings_of(ctx.db, env), None, None
    try:
        target = service.target_of(ctx.db, env)
    except Conflict as e:
        problem = e.message
    problem = problem or service.agent_problem(ctx.db, env, Operation.MOBILE_EXECUTE_SCENARIO)
    return MobileSettingsOut(
        environment_id=env.id, platform=platform, build_id=row and row.build_id, installed_app_id=row and row.installed_app_id,
        device=row and row.device, app_id=target and target.app_id, version=target.version if target else "", problem=problem)


@router.get("/environments/{environment_id}/mobile", response_model=MobileSettingsOut)
def get_settings(environment_id: str, ctx: Reader):
    return _settings(ctx, ctx.get(Environment, environment_id))


@router.put("/environments/{environment_id}/mobile", response_model=MobileSettingsOut)
def put_settings(environment_id: str, body: MobileSettingsIn, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    env = ctx.get(Environment, environment_id)
    build = ctx.get(MobileBuild, body.build_id) if body.build_id else None
    service.put_settings(ctx.db, env, build=build, installed_app_id=body.installed_app_id, device=body.device)
    ctx.audit("environment.mobile_updated", "environment", env.id, project_id=env.project_id, **body.model_dump())
    return _settings(ctx, env)
