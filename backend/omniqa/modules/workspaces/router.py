from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Project, Workspace

router = APIRouter(prefix="/workspaces")


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    created_at: datetime


@router.get("", response_model=PageOut[WorkspaceOut])
def list_workspaces(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    q = select(Workspace).where(Workspace.organization_id == ctx.org_id)
    return paginate(ctx.db, q, Workspace, page, WorkspaceOut.model_validate)


@router.post("", response_model=WorkspaceOut, status_code=201)
def create_workspace(body: WorkspaceIn, ctx: Annotated[Ctx, Depends(require("org:manage"))]):
    row = Workspace(organization_id=ctx.org_id, name=body.name.strip())
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("workspace.created", "workspace", row.id, name=row.name)
    return row


@router.patch("/{workspace_id}", response_model=WorkspaceOut)
def rename_workspace(workspace_id: str, body: WorkspaceIn, ctx: Annotated[Ctx, Depends(require("org:manage"))]):
    row = ctx.get(Workspace, workspace_id)
    ctx.audit("workspace.renamed", "workspace", row.id, old=row.name, new=body.name.strip())
    row.name = body.name.strip()
    return row


@router.delete("/{workspace_id}", status_code=204)
def delete_workspace(workspace_id: str, ctx: Annotated[Ctx, Depends(require("org:manage"))]):
    row = ctx.get(Workspace, workspace_id)
    if ctx.db.scalar(select(Project.id).where(Project.workspace_id == row.id).limit(1)):
        raise Conflict("Move or delete the workspace's projects first.")
    ctx.audit("workspace.deleted", "workspace", row.id, name=row.name)
    ctx.db.delete(row)
