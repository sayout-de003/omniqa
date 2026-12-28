import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from ...core.context import Ctx, require
from ...core.errors import AppError, Invalid, NotFound, Unauthenticated, Unavailable
from ...db import models as m
from . import service

router = APIRouter()
MAX_BODY = 25 * 1024 * 1024  # GitHub's own limit


class Triggers(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pull_request: bool = True
    commit: bool = True
    deployment: bool = Field(True, description="After a deployment to an environment with the same name or host")
    fork_pull_request: bool = Field(True, description="Needs pull_request too. Always waits for a person's approval")


class GatePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    critical_scenarios_pass: bool = True
    no_open_critical_findings: bool = True
    no_new_high_security_findings: bool = True
    api_contract_tests_pass: bool = True
    no_regressions: bool = True
    require_complete_run: bool = False
    max_open_high_findings: int | None = Field(None, ge=0)
    min_feature_coverage_percent: float | None = Field(None, ge=0, le=100)
    require_readiness: bool = Field(False, description="Every rule of the project's readiness policy has to pass. Unknown is not a pass")
    min_quality_index: float | None = Field(None, ge=0, le=100, description="A run without an index does not pass")
    environment_id: str | None = None
    triggers: Triggers = Triggers()


@router.get("/projects/{project_id}/quality-gate")
def get_gate(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> GatePolicy:
    stored = ctx.get(m.Project, project_id).quality_gate
    return GatePolicy(**{k: v for k, v in stored.items() if k in GatePolicy.model_fields})


@router.put("/projects/{project_id}/quality-gate")
def put_gate(project_id: str, body: GatePolicy, ctx: Annotated[Ctx, Depends(require("environments:manage"))]) -> GatePolicy:
    project = ctx.get(m.Project, project_id)
    if body.environment_id and ctx.get(m.Environment, body.environment_id).project_id != project_id:
        raise NotFound("Environment not found")
    project.quality_gate = body.model_dump(mode="json")
    ctx.audit("quality_gate.updated", "project", project_id, policy=project.quality_gate)
    return body


async def read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise AppError("The payload is too large.", code="too_large")
    return bytes(body)


@router.post("/ci/github/webhook", status_code=202)
async def github_webhook(request: Request) -> dict[str, Any]:
    from ...adapters.github import verify_webhook

    secret = service.webhook_secret()
    if not secret:
        raise Unavailable("GitHub webhooks are not configured.")
    body = await read_body(request)
    if not verify_webhook(secret, body, request.headers.get("x-hub-signature-256", "")):
        raise Unauthenticated("Invalid webhook signature")
    try:
        payload = json.loads(body)
        event = request.headers.get("x-github-event", "")
        return {"run_ids": await run_in_threadpool(service.handle_webhook, event, payload)}
    except (json.JSONDecodeError, KeyError, TypeError):
        raise Invalid("The webhook payload has an unexpected format.") from None
