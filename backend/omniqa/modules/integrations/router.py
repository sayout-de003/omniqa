from datetime import datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.config import get_settings
from ...core.context import Ctx, _permissions, require
from ...core.crypto import new_token
from ...core.errors import AppError, Conflict, Forbidden, Invalid
from ...core.pagination import Page, PageOut, paginate
from ...core.tenancy import tenant_session
from ...db.models import AuditEvent, Integration, Project, Repository, WorkerAgent, now
from ..auth.router import CurrentUser
from . import service

router = APIRouter()
ONLINE = timedelta(seconds=90)


class IntegrationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    name: str
    state: str
    state_detail: str
    created_at: datetime


class ConnectOut(BaseModel):
    integration_id: str
    url: str = Field(description="Send the browser here")


class RemoteRepository(BaseModel):
    full_name: str
    private: bool
    default_branch: str


class RepositoryIn(BaseModel):
    provider: Literal["github", "git", "local"]
    full_name: str = Field(min_length=1, max_length=300, description="owner/name, https clone URL, or local folder")
    default_branch: str | None = Field(None, max_length=200, pattern=r"^[^\s~^:?*\[\\-][^\s~^:?*\[\\]*$")
    integration_id: str | None = Field(None, description="github")
    agent_id: str | None = Field(None, description="local")


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    provider: str
    full_name: str
    default_branch: str
    integration_id: str | None
    agent_id: str | None
    state: str
    state_detail: str
    created_at: datetime


class CheckOut(BaseModel):
    job_id: str | None
    state: str


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class AgentOut(BaseModel):
    id: str
    name: str
    online: bool
    operations: list[str]
    local_paths: list[str]
    version: str
    last_seen_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class AgentCreated(AgentOut):
    token: str = Field(description="Shown only this once")


# ---------------------------------------------------------------- GitHub
@router.post("/integrations/github/connect", response_model=ConnectOut, status_code=201)
def connect_github(user: CurrentUser, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    service.require_github()
    row = Integration(organization_id=ctx.org_id, kind="github", name="GitHub", state="pending_authorization")
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("integration.connect_started", "integration", row.id, kind="github")
    return ConnectOut(integration_id=row.id, url=service.github_install_url(row, user.id))


@router.get("/integrations/github/callback", include_in_schema=False)
def github_callback(user: CurrentUser, state: Annotated[str, Query(max_length=2000)],
                    installation_id: Annotated[str, Query(pattern=r"^\d{1,20}$")] = "",
                    code: Annotated[str, Query(max_length=200)] = ""):
    """GitHub sends the browser here. The organisation comes from the signed state, not from a header."""
    def back(**params: str) -> RedirectResponse:
        return RedirectResponse(f"{get_settings().dashboard_url}/settings/integrations?{urlencode(params)}", 303)

    try:
        service.require_github()
        claims = service.read_state(state)
        if claims["sub"] != user.id:
            raise Forbidden("Another person started this connection.", code="wrong_account")
        if "integrations:manage" not in _permissions(user, claims["org"]):
            raise Forbidden("Missing permission integrations:manage")
        if not installation_id or not code:
            # An organisation member asked an owner to approve, or authorisation during installation is off.
            raise Conflict("GitHub has not approved the installation yet.", code="installation_pending")
        if not service.user_can_access_installation(code, installation_id):
            raise Forbidden("Your GitHub account cannot access this installation.", code="installation_denied")
        with tenant_session(claims["org"]) as db:
            row = db.scalar(select(Integration).where(Integration.id == claims["intg"]).with_for_update())
            if row is None or row.state != "pending_authorization":
                raise Conflict("This connection request was already used.", code="invalid_state")
            row.state, row.state_detail, row.external_id = "connected", "", installation_id
            db.add(AuditEvent(organization_id=row.organization_id, actor_type="user", actor_id=user.id,
                              action="integration.connected", target_type="integration", target_id=row.id,
                              data={"kind": "github", "installation_id": installation_id}))
    except AppError as e:
        return back(github="error", reason=e.code)
    return back(github="connected")


@router.get("/integrations", response_model=PageOut[IntegrationOut])
def list_integrations(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    q = select(Integration).where(Integration.organization_id == ctx.org_id, Integration.kind == "github")
    return paginate(ctx.db, q, Integration, page, IntegrationOut.model_validate)


@router.get("/integrations/{integration_id}/repositories", response_model=PageOut[RemoteRepository])
def list_remote_repositories(integration_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    return {"items": service.available_repositories(ctx.get(Integration, integration_id))}


@router.delete("/integrations/{integration_id}", status_code=204)
def delete_integration(integration_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    """Forgets the connection here. The App stays installed until someone removes it on GitHub."""
    row = ctx.get(Integration, integration_id)
    for repo in ctx.db.scalars(select(Repository).where(Repository.integration_id == row.id)):
        repo.state, repo.state_detail = "revoked_access", "The GitHub connection was removed."
    ctx.audit("integration.deleted", "integration", row.id, kind=row.kind)
    ctx.db.flush()
    ctx.db.delete(row)


# ---------------------------------------------------------------- local agents
def _agent(row: WorkerAgent) -> dict:
    online = not row.revoked_at and bool(row.last_seen_at and row.last_seen_at > now() - ONLINE)
    return {"online": online, **{f: getattr(row, f) for f in AgentOut.model_fields if f != "online"}}


@router.post("/integrations/local-agent/register", response_model=AgentCreated, status_code=201)
def register_agent(body: AgentIn, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    from ..usage.service import check_count_limit

    check_count_limit(ctx.db, ctx.org_id, "local_agents")
    token, hashed = new_token("oqa")
    row = WorkerAgent(organization_id=ctx.org_id, name=body.name.strip(), token_hash=hashed)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("agent.registered", "worker_agent", row.id, name=row.name)
    return _agent(row) | {"token": token}


@router.get("/integrations/local-agents", response_model=PageOut[AgentOut])
def list_agents(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    return paginate(ctx.db, select(WorkerAgent).where(WorkerAgent.organization_id == ctx.org_id), WorkerAgent, page,
                    _agent)


@router.delete("/integrations/local-agents/{agent_id}", status_code=204)
def revoke_agent(agent_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = ctx.get(WorkerAgent, agent_id)
    row.revoked_at = row.revoked_at or now()
    ctx.audit("agent.revoked", "worker_agent", row.id, name=row.name)


# ---------------------------------------------------------------- repositories
@router.get("/projects/{project_id}/repositories", response_model=PageOut[RepositoryOut])
def list_repositories(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    return paginate(ctx.db, select(Repository).where(Repository.project_id == project.id), Repository, page,
                    RepositoryOut.model_validate)


@router.post("/projects/{project_id}/repositories", response_model=RepositoryOut, status_code=201)
def add_repository(project_id: str, body: RepositoryIn, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    from ..usage.service import require_feature

    project = ctx.get(Project, project_id)
    name, branch, integration_id, agent_id = body.full_name.strip(), body.default_branch, None, None
    if body.provider == "github":
        if not body.integration_id:
            raise Invalid("Choose a GitHub connection. For a public repository you can also use its https clone URL.")
        integration = ctx.get(Integration, body.integration_id)
        found = next((r for r in service.available_repositories(integration)
                      if r["full_name"].lower() == name.lower()), None)
        if not found:
            raise Invalid("OmniQA cannot see this repository. Give the GitHub App access to it first.",
                          code="repository_not_accessible")
        if found["private"]:
            require_feature(ctx.db, ctx.org_id, "private_repositories")
        name, branch, integration_id = found["full_name"], branch or found["default_branch"], integration.id
    elif body.provider == "git":
        name = service.check_clone_url(name)
    else:
        if not body.agent_id:
            raise Invalid("Choose the local agent that can read this folder.")
        agent = ctx.get(WorkerAgent, body.agent_id)
        name, agent_id = service.check_local_path(agent, name), agent.id
    if ctx.db.scalar(select(Repository.id).where(Repository.project_id == project.id,
                                                 Repository.provider == body.provider, Repository.full_name == name)):
        raise Conflict("This repository is already connected to the project.")
    row = Repository(organization_id=ctx.org_id, project_id=project.id, provider=body.provider, full_name=name,
                     default_branch=branch or "main", integration_id=integration_id, agent_id=agent_id)
    ctx.db.add(row)
    ctx.db.flush()
    service.check_repository(ctx.db, row)
    ctx.audit("repository.connected", "repository", row.id, project_id=project.id, provider=row.provider, name=name)
    return row


@router.get("/repositories/{repository_id}", response_model=RepositoryOut)
def get_repository(repository_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    return ctx.get(Repository, repository_id)


@router.post("/repositories/{repository_id}/check", response_model=CheckOut, status_code=202)
def check_repository(repository_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = ctx.get(Repository, repository_id)
    job_id = service.check_repository(ctx.db, row)
    ctx.audit("repository.check_started", "repository", row.id, project_id=row.project_id)
    return CheckOut(job_id=job_id, state=row.state)


@router.delete("/repositories/{repository_id}", status_code=204)
def remove_repository(repository_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = ctx.get(Repository, repository_id)
    ctx.audit("repository.disconnected", "repository", row.id, project_id=row.project_id, name=row.full_name)
    ctx.db.delete(row)
