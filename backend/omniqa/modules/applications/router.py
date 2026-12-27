from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Application, ApplicationVersion, Project

router = APIRouter()


class ApplicationIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["web", "api", "desktop"] = Field(
        "web", description="android and ios are not supported yet: no mobile workers exist")


class ApplicationPatch(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class ApplicationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    name: str
    kind: str
    created_at: datetime


class VersionIn(BaseModel):
    version: str = Field(min_length=1, max_length=120)
    commit_sha: str | None = Field(None, pattern=r"^[0-9a-f]{7,64}$")


class VersionOut(VersionIn):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime


@router.get("/projects/{project_id}/applications", response_model=PageOut[ApplicationOut])
def list_applications(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    return paginate(ctx.db, select(Application).where(Application.project_id == project.id), Application, page,
                    ApplicationOut.model_validate)


@router.post("/projects/{project_id}/applications", response_model=ApplicationOut, status_code=201)
def create_application(project_id: str, body: ApplicationIn,
                       ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    project = ctx.get(Project, project_id)
    row = Application(organization_id=ctx.org_id, project_id=project.id, name=body.name.strip(), kind=body.kind)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("application.created", "application", row.id, project_id=project.id, kind=row.kind)
    return row


@router.patch("/applications/{application_id}", response_model=ApplicationOut)
def rename_application(application_id: str, body: ApplicationPatch,
                       ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = ctx.get(Application, application_id)
    row.name = body.name.strip()
    ctx.audit("application.updated", "application", row.id, project_id=row.project_id)
    return row


@router.delete("/applications/{application_id}", status_code=204)
def delete_application(application_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = ctx.get(Application, application_id)
    ctx.audit("application.deleted", "application", row.id, project_id=row.project_id, name=row.name)
    ctx.db.delete(row)


@router.get("/applications/{application_id}/versions", response_model=PageOut[VersionOut])
def list_versions(application_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    row = ctx.get(Application, application_id)
    return paginate(ctx.db, select(ApplicationVersion).where(ApplicationVersion.application_id == row.id),
                    ApplicationVersion, page, VersionOut.model_validate)


@router.post("/applications/{application_id}/versions", response_model=VersionOut, status_code=201)
def add_version(application_id: str, body: VersionIn, ctx: Annotated[Ctx, Depends(require("runs:execute"))]):
    app = ctx.get(Application, application_id)
    if ctx.db.scalar(select(ApplicationVersion.id).where(ApplicationVersion.application_id == app.id,
                                                         ApplicationVersion.version == body.version)):
        raise Conflict("This version is already registered.")
    row = ApplicationVersion(organization_id=ctx.org_id, application_id=app.id, **body.model_dump())
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("application.version_added", "application", app.id, project_id=app.project_id, version=body.version)
    return row
