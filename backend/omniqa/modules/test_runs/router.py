import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Any, Literal

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from omniqa_contracts.enums import TERMINAL_RUN
from omniqa_contracts.protocol import LiveFrame, LiveInput
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...core.events import listener, run_channel
from ...core.pagination import Page, paginate
from ...core.tenancy import tenant_session
from ...db import models as m
from ...workflows.client import signal_run
from ..jobs import live
from . import service

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Runner = Annotated[Ctx, Depends(require("runs:execute"))]
STREAM_SECONDS = 15 * 60  # then the client reconnects, which checks its access again


class BudgetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timeout_seconds: int | None = Field(None, ge=30, le=3600)
    max_actions: int | None = Field(None, ge=1, le=2000)
    max_depth: int | None = Field(None, ge=1, le=20)
    max_states: int | None = Field(None, ge=1, le=1000)


class VisualConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    components: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        [], max_length=20, description="CSS selectors, each compared on its own")
    themes: list[Literal["light", "dark"]] = Field(["light"], min_length=1, max_length=2)
    reduced_motion: bool = False


class CompatibilityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browsers: list[Literal["firefox", "webkit"]] = Field(min_length=1, max_length=2)
    scenario_ids: list[str] = Field([], max_length=200, description="Empty = the most important browser scenarios of the run")
    max_scenarios: int = Field(20, ge=1, le=200)


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exploration_mode: Literal["guided", "autonomous", "targeted", "regression", "risk", "post_deploy"] = "autonomous"
    focus_urls: list[str] = Field([], max_length=50, description="Needed for guided exploration")
    focus_features: list[str] = Field([], max_length=50, description="Feature ids, for targeted exploration")
    graphql_url: str | None = Field(None, max_length=2000, description="Default: the usual addresses and observed traffic")
    scenario_ids: list[str] = Field([], max_length=1000)
    suite_id: str | None = None
    categories: list[str] = []
    changed_files: list[str] = Field([], max_length=5000)
    max_scenarios: int | None = Field(None, ge=1, le=2000)
    max_parallel: int | None = Field(None, ge=1, le=20)
    audits: list[Literal["accessibility", "visual", "security_headers", "performance", "layout", "ux"]] | None = Field(
        None, description="Default: all of them. A run that is not a full run leaves out ux")
    checks: list[Literal["database", "load", "rules", "dependencies"]] | None = Field(
        None, description="Checks to include. Default: the ones enabled for the project")
    visual: VisualConfig = VisualConfig()
    compatibility: CompatibilityConfig | None = Field(None, description="Repeat browser scenarios in other browsers")
    record_video: bool = False
    allow_destructive: bool | None = None
    allow_security_active: bool | None = None
    skip_repository: bool = False
    use_llm: bool = True
    application_version: str | None = Field(None, max_length=120)
    budget: BudgetIn = BudgetIn()


class RunIn(BaseModel):
    environment_id: str
    kind: Literal["full", "discovery", "regression", "targeted", "verify"] = "full"
    repository_id: str | None = None
    commit_sha: str | None = Field(None, pattern=r"^[0-9a-fA-F]{7,64}$")
    branch: str | None = Field(None, max_length=200)
    pull_request: int | None = Field(None, ge=1)
    config: RunConfig = RunConfig()


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    environment_id: str
    repository_id: str | None
    kind: str
    trigger: str
    status: str
    status_detail: str
    needs_approval: bool
    pause_requested: bool
    cancel_requested: bool
    config: dict[str, Any]
    commit_sha: str | None
    branch: str | None
    pull_request: int | None
    application_version: str | None
    trace_id: str
    summary: dict[str, Any]
    gate: dict[str, Any]
    approved_by: str | None
    created_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunPage(BaseModel):
    items: list[RunOut]
    next_cursor: str | None


class ExecutionOut(BaseModel):
    id: str
    scenario_id: str
    scenario_version_id: str
    scenario_title: str
    category: str
    priority: int
    risk: str
    purpose: str
    attempt: int
    status: str
    flaky: bool
    quarantined: bool
    failure_classification: str | None
    result: dict[str, Any] | None
    started_at: datetime | None
    finished_at: datetime | None


class ExecutionPage(BaseModel):
    items: list[ExecutionOut]
    next_cursor: str | None


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    type: str
    message: str
    data: dict[str, Any]
    job_id: str | None
    at: datetime


class EventPage(BaseModel):
    items: list[EventOut]
    last_id: int
    run_status: str


def _out(run: m.TestRun) -> RunOut:
    fields = {k: getattr(run, k) for k in RunOut.model_fields if k != "needs_approval"}
    if run.pause_requested and run.status not in TERMINAL_RUN:
        fields["status"] = "paused"
    return RunOut(**fields, needs_approval=run.status == "queued" and service.needs_approval(run))


@router.post("/projects/{project_id}/test-runs", status_code=201)
def create(project_id: str, body: RunIn, ctx: Runner,
           idempotency_key: Annotated[str | None, Header(max_length=70)] = None) -> RunOut:
    ctx.get(m.Project, project_id)
    if (body.config.allow_security_active or "security" in body.config.categories) and \
            not ctx.permissions & {"security:manage", "runs:approve_sensitive"}:
        raise Forbidden("Missing permission security:manage")
    run = service.create_run(
        ctx.db, organization_id=ctx.org_id, project_id=project_id, environment_id=body.environment_id, kind=body.kind,
        trigger="api" if ctx.principal.kind == "api_key" else "manual",
        config=body.config.model_dump(mode="json", exclude_none=True), repository_id=body.repository_id,
        commit_sha=body.commit_sha, branch=body.branch, pull_request=body.pull_request, created_by=ctx.principal.id,
        idempotency_key=f"api:{idempotency_key}" if idempotency_key else None)
    ctx.audit("run.created", "test_run", run.id, kind=run.kind)
    ctx.db.commit()
    service.start_workflow(run)
    return _out(run)


@router.get("/projects/{project_id}/test-runs")
def list_runs(project_id: str, ctx: Reader, page: Page, status: str | None = None, environment_id: str | None = None,
              branch: str | None = None, commit_sha: str | None = None, trigger: str | None = None) -> RunPage:
    ctx.get(m.Project, project_id)
    stmt = select(m.TestRun).where(m.TestRun.organization_id == ctx.org_id, m.TestRun.project_id == project_id)
    for column, value in ((m.TestRun.status, status), (m.TestRun.environment_id, environment_id),
                          (m.TestRun.branch, branch), (m.TestRun.commit_sha, commit_sha), (m.TestRun.trigger, trigger)):
        if value is not None:
            stmt = stmt.where(column == value)
    return paginate(ctx.db, stmt, m.TestRun, page, _out)


@router.get("/test-runs/{run_id}")
def get_run(run_id: str, ctx: Reader) -> RunOut:
    return _out(ctx.get(m.TestRun, run_id))


@router.get("/test-runs/{run_id}/results")
def results(run_id: str, ctx: Reader, page: Page, status: str | None = None, purpose: str | None = None) -> ExecutionPage:
    ctx.get(m.TestRun, run_id)
    E, S = m.ScenarioExecution, m.Scenario
    stmt = select(E).where(E.organization_id == ctx.org_id, E.run_id == run_id)
    if status:
        stmt = stmt.where(E.status == status)
    if purpose:
        stmt = stmt.where(E.purpose == purpose)
    scenarios = {s.id: s for s in ctx.db.scalars(select(S).where(S.id.in_(
        select(E.scenario_id).where(E.run_id == run_id))))}

    def out(e: m.ScenarioExecution) -> ExecutionOut:
        s = scenarios[e.scenario_id]
        return ExecutionOut(
            id=e.id, scenario_id=s.id, scenario_version_id=e.scenario_version_id, scenario_title=s.title, category=s.category,
            priority=s.priority, risk=s.risk, purpose=e.purpose, attempt=e.attempt, status=e.status, flaky=e.flaky,
            quarantined=s.quarantined, failure_classification=e.failure_classification, result=e.result,
            started_at=e.started_at, finished_at=e.finished_at)

    return paginate(ctx.db, stmt, E, page, out)


def _control(ctx: Ctx, run_id: str, action, signal: str) -> RunOut:
    run = ctx.get(m.TestRun, run_id)
    action(ctx.db, run)
    ctx.audit(f"run.{signal}", "test_run", run.id)
    ctx.db.commit()
    signal_run(run.id, signal)
    return _out(run)


@router.post("/test-runs/{run_id}/pause")
def pause(run_id: str, ctx: Runner) -> RunOut:
    return _control(ctx, run_id, service.pause, "pause")


@router.post("/test-runs/{run_id}/resume")
def resume(run_id: str, ctx: Runner) -> RunOut:
    return _control(ctx, run_id, service.resume, "resume")


@router.post("/test-runs/{run_id}/cancel")
def cancel(run_id: str, ctx: Runner) -> RunOut:
    return _control(ctx, run_id, service.cancel, "cancel")


@router.post("/test-runs/{run_id}/approve")
def approve(run_id: str, ctx: Annotated[Ctx, Depends(require("runs:approve_sensitive"))]) -> RunOut:
    run = ctx.get(m.TestRun, run_id)
    if ctx.principal.kind != "user":
        raise Forbidden("A signed-in person has to approve this run, not an API key.")
    service.approve(ctx.db, run, ctx.principal.user_id)
    ctx.audit("run.approved", "test_run", run.id, reasons=run.config.get("approval_reasons"))
    ctx.db.commit()
    service.start_workflow(run)
    return _out(run)


# ---------------------------------------------------------------- live view
class LiveJob(BaseModel):
    job_id: str
    operation: str
    control: bool = Field(description="A person can take over this one")


class LiveOut(BaseModel):
    jobs: list[LiveJob] = Field(description="Tests of this run that send pictures now")
    job_id: str | None
    number: int = Field(description="Send it as `after` with the next question")
    frame: LiveFrame | None = Field(description="Null when there is nothing newer than `after`")
    held: Literal["you", "someone"] | None = Field(description="Who has taken over")


class LiveTake(BaseModel):
    job_id: str


class LiveInputs(LiveTake):
    inputs: list[LiveInput] = Field(min_length=1, max_length=50)


def _live_job(ctx: Ctx, run_id: str, job_id: str) -> m.TestJob:
    job = ctx.get(m.TestJob, job_id)
    if job.run_id != ctx.get(m.TestRun, run_id).id:
        raise NotFound("TestJob not found")
    return job


@router.get("/test-runs/{run_id}/live")
def live_view(run_id: str, ctx: Reader, job_id: Annotated[str | None, Query(max_length=60)] = None,
              after: Annotated[int, Query(ge=0)] = 0) -> LiveOut:
    """The newest picture of what the run is doing. Ask a few times a second. Pictures start some seconds after the first."""
    run = ctx.get(m.TestRun, run_id)
    if run.status in TERMINAL_RUN:
        return LiveOut(jobs=[], job_id=None, number=0, frame=None, held=None)
    ctx.db.commit()  # the connection goes back before Redis is asked
    v = live.view(run_id, ctx.principal.id, agent=ctx.principal.kind == "api_key", job_id=job_id, after=after)
    held = None if v.holder is None else "you" if v.holder == ctx.principal.id else "someone"
    return LiveOut(jobs=[LiveJob(**j) for j in v.jobs], job_id=v.job_id, number=v.number, frame=v.frame, held=held)


@router.post("/test-runs/{run_id}/live/take", status_code=204)
def live_take(run_id: str, body: LiveTake, ctx: Runner) -> None:
    """The test waits, and `live/input` acts in its browser until `live/release`. The project's rules still apply."""
    job = _live_job(ctx, run_id, body.job_id)
    if job.status != "leased":
        raise Conflict("This test is not running any more.")
    live.take(job.id, ctx.principal.id, agent=ctx.principal.kind == "api_key")
    ctx.audit("run.taken_over", "test_run", run_id, job_id=job.id)
    service.emit(ctx.db, run_id, "live.taken", "A person has taken over." if ctx.principal.kind == "user" else
                 "An AI agent has taken over.", {}, job_id=job.id)


@router.post("/test-runs/{run_id}/live/release", status_code=204)
def live_release(run_id: str, body: LiveTake, ctx: Runner) -> None:
    job = _live_job(ctx, run_id, body.job_id)
    live.release(job.id, ctx.principal.id)
    service.emit(ctx.db, run_id, "live.released", "OmniQA goes on from here.", {}, job_id=job.id)


@router.post("/test-runs/{run_id}/live/input", status_code=204)
def live_input(run_id: str, body: LiveInputs, ctx: Runner) -> None:
    live.send(_live_job(ctx, run_id, body.job_id).id, ctx.principal.id, body.inputs)


def _events(org_id: str, run_id: str, after: int, limit: int = 500) -> tuple[list[EventOut], str]:
    with tenant_session(org_id) as db:
        # The status is read first: a terminal status then guarantees that its events are in the result.
        status = db.scalar(select(m.TestRun.status).where(m.TestRun.id == run_id))
        rows = db.scalars(select(m.ExecutionEvent).where(m.ExecutionEvent.run_id == run_id, m.ExecutionEvent.id > after)
                          .order_by(m.ExecutionEvent.id).limit(limit))
        return [EventOut.model_validate(r) for r in rows], status


@router.get("/test-runs/{run_id}/events", response_model=EventPage)
def events(run_id: str, request: Request, ctx: Reader, after: Annotated[int, Query(ge=0)] = 0,
           last_event_id: Annotated[str | None, Header()] = None):
    """JSON page of events after `after`, or a live stream when the client accepts text/event-stream."""
    ctx.get(m.TestRun, run_id)
    if last_event_id:
        if not last_event_id.isdigit():
            raise Invalid("Last-Event-ID must be a number")
        after = int(last_event_id)
    if "text/event-stream" not in request.headers.get("accept", ""):
        items, status = _events(ctx.org_id, run_id, after)
        return EventPage(items=items, last_id=items[-1].id if items else after, run_status=status)
    return StreamingResponse(_stream(ctx.org_id, run_id, after), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def _stream(org_id: str, run_id: str, after: int) -> AsyncIterator[str]:
    client = listener()
    pubsub = client.pubsub()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STREAM_SECONDS
    try:
        subscribed = True
        try:
            await pubsub.subscribe(run_channel(org_id, run_id))
        except aioredis.RedisError:
            subscribed = False
        yield "retry: 2000\n\n"
        quiet_since = loop.time()
        while loop.time() < deadline:
            items, status = await run_in_threadpool(_events, org_id, run_id, after)
            for e in items:
                after = e.id
                yield f"id: {e.id}\nevent: {e.type}\ndata: {e.model_dump_json()}\n\n"
            if items:
                quiet_since = loop.time()
                continue
            if status is None or status in TERMINAL_RUN:
                yield f"event: end\ndata: {json.dumps({'status': status})}\n\n"
                return
            if loop.time() - quiet_since > 15:
                quiet_since = loop.time()
                yield ": keep-alive\n\n"
            try:
                if not subscribed:
                    raise aioredis.RedisError
                await pubsub.get_message(ignore_subscribe_messages=True, timeout=2)
            except aioredis.RedisError:
                subscribed = False
                await asyncio.sleep(2)
    finally:
        await pubsub.aclose()
        await client.aclose()
