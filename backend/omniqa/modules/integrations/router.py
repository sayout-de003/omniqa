from datetime import datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...adapters import bitbucket, gitlab
from ...core.config import get_settings
from ...core.context import Ctx, _permissions, require
from ...core.crypto import new_token
from ...core.errors import AppError, Conflict, Forbidden, Invalid, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...core.tenancy import tenant_session
from ...db.models import AuditEvent, Integration, Project, Repository, WebhookEndpoint, WorkerAgent, now
from ..auth.router import CurrentUser
from . import connections, service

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
    auth: str | None = Field(None, description="oauth or token; GitLab and Bitbucket")
    access: str | None = Field(None, description="read or write; GitLab and Bitbucket")
    base_url: str | None = Field(None, description="GitLab")


class OAuthIn(BaseModel):
    access: Literal["read", "write"] = Field("write", description="read: analysis only, without results or repairs")
    base_url: str | None = Field(None, max_length=300, description="gitlab. Absent = gitlab.com")
    client_id: str | None = Field(None, max_length=200, description="gitlab. The OAuth application on your own server")
    client_secret: str | None = Field(None, max_length=300, repr=False)


class TokenIn(BaseModel):
    token: str = Field(min_length=8, max_length=1000, repr=False, description="Project or repository access token. Write-only")
    access: Literal["read", "write"] = "write"
    base_url: str | None = Field(None, max_length=300, description="gitlab. Absent = gitlab.com")
    repository: str | None = Field(None, max_length=200, description="bitbucket. workspace/repository of the token")


class RepositoryWebhook(BaseModel):
    installed: bool = Field(description="Registered at the service by OmniQA")
    detail: str = Field(description="Why it could not be registered")
    url: str
    secret: str | None = Field(None, description="To add the webhook by hand. Only in the answer to POST with reveal=true")
    events: list[str]
    last_received_at: datetime | None


class ConnectOut(BaseModel):
    integration_id: str
    url: str = Field(description="Send the browser here")


class RemoteRepository(BaseModel):
    full_name: str
    private: bool
    default_branch: str


class RepositoryIn(BaseModel):
    provider: Literal["github", "gitlab", "bitbucket", "git", "local"]
    full_name: str = Field(min_length=1, max_length=300, description="owner/name, https clone URL, or local folder")
    default_branch: str | None = Field(None, max_length=200, pattern=r"^[^\s~^:?*\[\\-][^\s~^:?*\[\\]*$")
    integration_id: str | None = Field(None, description="github, gitlab and bitbucket")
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


# ---------------------------------------------------------------- GitLab and Bitbucket
Host = Literal["gitlab", "bitbucket"]


def _integration(row: Integration) -> IntegrationOut:
    out = IntegrationOut.model_validate(row)
    return out.model_copy(update={k: row.config.get(k) for k in ("auth", "access", "base_url")})


@router.post("/integrations/{provider}/connect", response_model=ConnectOut, status_code=201)
def connect_host(provider: Host, body: OAuthIn, user: CurrentUser, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    """Sign in at the service. For GitHub use /integrations/github/connect."""
    row, url = connections.start_oauth(ctx.db, ctx.org_id, user.id, provider, base=body.base_url, access=body.access,
                                       client_id=body.client_id, client_secret=body.client_secret)
    ctx.audit("integration.connect_started", "integration", row.id, kind=provider)
    return ConnectOut(integration_id=row.id, url=url)


@router.post("/integrations/{provider}/token", response_model=IntegrationOut, status_code=201)
def connect_host_with_token(provider: Host, body: TokenIn, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = connections.connect_token(ctx.db, ctx.org_id, provider, token=body.token.strip(), base=body.base_url,
                                    repository=(body.repository or "").strip() or None, access=body.access)
    ctx.audit("integration.connected", "integration", row.id, kind=provider, auth="token", access=body.access)
    return _integration(row)


@router.get("/integrations/{provider}/callback", include_in_schema=False)
def host_callback(provider: Host, user: CurrentUser, state: Annotated[str, Query(max_length=2000)],
                  code: Annotated[str, Query(max_length=1000)] = ""):
    """The service sends the browser here. As with GitHub, the organisation comes from the signed state."""
    try:
        claims = connections.read_state(state, provider)
        if claims["sub"] != user.id:
            raise Forbidden("Another person started this connection.", code="wrong_account")
        if "integrations:manage" not in _permissions(user, claims["org"]):
            raise Forbidden("Missing permission integrations:manage")
        if not code:
            raise Conflict("The access was not granted.", code="access_denied")
        with tenant_session(claims["org"]) as db:
            row = db.scalar(select(Integration).where(Integration.id == claims["intg"]).with_for_update())
            if row is None or row.state != "pending_authorization":
                raise Conflict("This connection request was already used.", code="invalid_state")
            connections.finish_oauth(row, code)
            db.add(AuditEvent(organization_id=row.organization_id, actor_type="user", actor_id=user.id,
                              action="integration.connected", target_type="integration", target_id=row.id,
                              data={"kind": provider, "auth": "oauth"}))
        params = {provider: "connected"}
    except AppError as e:
        params = {provider: "error", "reason": e.code}
    return RedirectResponse(f"{get_settings().dashboard_url}/settings/integrations?{urlencode(params)}", 303)


@router.get("/integrations", response_model=PageOut[IntegrationOut])
def list_integrations(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    q = select(Integration).where(Integration.organization_id == ctx.org_id, Integration.kind.in_(connections.HOSTS))
    return paginate(ctx.db, q, Integration, page, _integration)


@router.get("/integrations/{integration_id}/repositories", response_model=PageOut[RemoteRepository])
def list_remote_repositories(integration_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    return {"items": service.available_repositories(ctx.get(Integration, integration_id))}


@router.delete("/integrations/{integration_id}", status_code=204)
def delete_integration(integration_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    """Forgets the connection here. A GitHub App stays installed until someone removes it on GitHub, and an access
    token stays valid until someone revokes it."""
    row = ctx.get(Integration, integration_id)
    connections.disconnect(ctx.db, row)
    for repo in ctx.db.scalars(select(Repository).where(Repository.integration_id == row.id)):
        repo.state, repo.state_detail = "revoked_access", "The connection was removed."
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
    if body.provider in connections.HOSTS:
        label = connections.LABELS[body.provider]
        if not body.integration_id:
            raise Invalid(f"Choose a {label} connection. For a public repository you can also use its https clone URL.")
        integration = ctx.get(Integration, body.integration_id)
        if integration.kind != body.provider:
            raise Invalid(f"This is not a {label} connection.")
        found = next((r for r in service.available_repositories(integration)
                      if r["full_name"].lower() == name.lower()), None)
        if not found:
            raise Invalid(f"OmniQA cannot see this repository. Give the {label} connection access to it first.",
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
    if row.provider in ("gitlab", "bitbucket"):
        connections.install_webhook(ctx.db, row)
    ctx.audit("repository.connected", "repository", row.id, project_id=project.id, provider=row.provider, name=name)
    return row


def _webhook(row: WebhookEndpoint, *, reveal: bool = False) -> RepositoryWebhook:
    secret = connections.endpoint_secret(row) if reveal else None
    if secret and row.kind == "gitlab":
        secret = gitlab.plain_token(secret)  # what a person enters as "Secret token"
    return RepositoryWebhook(
        installed=bool(row.external_id) and not row.detail, detail=row.detail, url=connections.endpoint_url(row), secret=secret,
        events=bitbucket.EVENTS if row.kind == "bitbucket" else ["push", "merge_requests", "deployment"],
        last_received_at=row.last_received_at)


@router.get("/repositories/{repository_id}/webhook", response_model=RepositoryWebhook)
def get_repository_webhook(repository_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = connections.repository_endpoint(ctx.db, ctx.get(Repository, repository_id))
    if row is None:
        raise NotFound("This repository has no webhook of its own.")
    return _webhook(row)


@router.post("/repositories/{repository_id}/webhook", response_model=RepositoryWebhook)
def install_repository_webhook(repository_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))],
                               reveal: Annotated[bool, Query(description="Show the secret, to add the webhook by hand")] = False):
    """Registers the webhook at GitLab or Bitbucket, or tries again."""
    repo = ctx.get(Repository, repository_id)
    row = connections.install_webhook(ctx.db, repo)
    ctx.audit("repository.webhook_installed", "repository", repo.id, project_id=repo.project_id, ok=not row.detail, revealed=reveal)
    return _webhook(row, reveal=reveal)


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
    connections.remove_webhook(ctx.db, row)
    ctx.audit("repository.disconnected", "repository", row.id, project_id=row.project_id, name=row.full_name)
    ctx.db.delete(row)
