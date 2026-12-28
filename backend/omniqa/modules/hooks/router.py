from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Environment, Project, Repository, WebhookEndpoint
from ..ci.router import read_body
from ..integrations.connections import endpoint_url, new_endpoint
from . import service

router = APIRouter()


class Received(BaseModel):
    run_ids: list[str]


class TriggerIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    environment_id: str = Field(description="Where the pipeline deploys to")
    repository_id: str | None = Field(None, description="Results go to this repository's commit")


class TriggerOut(BaseModel):
    id: str
    name: str
    environment_id: str
    repository_id: str | None
    url: str
    last_received_at: datetime | None
    created_at: datetime


class TriggerCreated(TriggerOut):
    secret: str = Field(description="Shown only this once")


def _out(row: WebhookEndpoint) -> dict:
    return {f: getattr(row, f) for f in TriggerOut.model_fields if f != "url"} | {"url": endpoint_url(row)}


@router.post("/hooks/{endpoint_id}")
async def receive(endpoint_id: str, request: Request) -> Received:
    """For GitLab, Bitbucket, Jira, Linear and deployment pipelines. Answers 200, as Linear accepts nothing else."""
    body = await read_body(request)
    return Received(run_ids=await run_in_threadpool(service.receive, endpoint_id, request.headers, body))


@router.get("/projects/{project_id}/deployment-triggers", response_model=PageOut[TriggerOut])
def list_triggers(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    q = select(WebhookEndpoint).where(WebhookEndpoint.project_id == project.id, WebhookEndpoint.kind == "deploy")
    return paginate(ctx.db, q, WebhookEndpoint, page, _out)


@router.post("/projects/{project_id}/deployment-triggers", response_model=TriggerCreated, status_code=201)
def create_trigger(project_id: str, body: TriggerIn, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    """An address that a pipeline calls after a deployment. Production runs still wait for an approval."""
    project = ctx.get(Project, project_id)
    if ctx.get(Environment, body.environment_id).project_id != project.id:
        raise NotFound("Environment not found")
    if body.repository_id and ctx.get(Repository, body.repository_id).project_id != project.id:
        raise NotFound("Repository not found")
    row, secret = new_endpoint(ctx.db, ctx.org_id, "deploy", name=body.name.strip(), project_id=project.id,
                               environment_id=body.environment_id, repository_id=body.repository_id)
    ctx.audit("deployment_trigger.created", "webhook_endpoint", row.id, project_id=project.id, environment_id=body.environment_id)
    return _out(row) | {"secret": secret}


@router.delete("/deployment-triggers/{trigger_id}", status_code=204)
def delete_trigger(trigger_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(WebhookEndpoint, trigger_id)
    if row.kind != "deploy":
        raise NotFound("WebhookEndpoint not found")
    ctx.audit("deployment_trigger.deleted", "webhook_endpoint", row.id, project_id=row.project_id, name=row.name)
    ctx.db.delete(row)
