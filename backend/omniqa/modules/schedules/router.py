from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, paginate
from ...db import models as m
from ..test_runs.router import RunConfig
from . import service

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Writer = Annotated[Ctx, Depends(require("runs:execute"))]


class ScheduleConfig(RunConfig):
    kind: Literal["full", "discovery", "regression", "targeted"] = "regression"


class ScheduleIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    environment_id: str
    cron: str = Field(max_length=100, description="Five fields, UTC")
    run_config: ScheduleConfig = ScheduleConfig()
    enabled: bool = True


class SchedulePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    cron: str | None = Field(None, max_length=100)
    run_config: ScheduleConfig | None = None
    enabled: bool | None = None


class ScheduleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    environment_id: str
    name: str
    cron: str
    run_config: dict[str, Any]
    enabled: bool
    created_at: datetime


class SchedulePage(BaseModel):
    items: list[ScheduleOut]
    next_cursor: str | None


@router.get("/projects/{project_id}/schedules")
def list_schedules(project_id: str, ctx: Reader, page: Page) -> SchedulePage:
    ctx.get(m.Project, project_id)
    return paginate(ctx.db, select(m.Schedule).where(m.Schedule.organization_id == ctx.org_id,
                                                     m.Schedule.project_id == project_id),
                    m.Schedule, page, ScheduleOut.model_validate)


@router.post("/projects/{project_id}/schedules", status_code=201)
def create(project_id: str, body: ScheduleIn, ctx: Writer) -> ScheduleOut:
    ctx.get(m.Project, project_id)
    if ctx.get(m.Environment, body.environment_id).project_id != project_id:
        raise NotFound("Environment not found")
    s = m.Schedule(organization_id=ctx.org_id, project_id=project_id, environment_id=body.environment_id, name=body.name,
                   cron=service.check_cron(body.cron), enabled=body.enabled,
                   run_config=body.run_config.model_dump(mode="json", exclude_none=True))
    ctx.db.add(s)
    ctx.db.flush()
    ctx.audit("schedule.created", "schedule", s.id, name=s.name)
    service.sync(s)
    return ScheduleOut.model_validate(s)


@router.patch("/schedules/{schedule_id}")
def update(schedule_id: str, body: SchedulePatch, ctx: Writer) -> ScheduleOut:
    s = ctx.get(m.Schedule, schedule_id)
    if body.name is not None:
        s.name = body.name
    if body.cron is not None:
        s.cron = service.check_cron(body.cron)
    if body.run_config is not None:
        s.run_config = body.run_config.model_dump(mode="json", exclude_none=True)
    if body.enabled is not None:
        s.enabled = body.enabled
    ctx.audit("schedule.updated", "schedule", s.id)
    ctx.db.flush()
    service.sync(s)
    return ScheduleOut.model_validate(s)


@router.delete("/schedules/{schedule_id}", status_code=204)
def delete(schedule_id: str, ctx: Writer) -> None:
    s = ctx.get(m.Schedule, schedule_id)
    ctx.audit("schedule.deleted", "schedule", s.id)
    ctx.db.delete(s)
    ctx.db.flush()
    service.remove(s)
