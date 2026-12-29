from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.config import get_settings
from ...core.context import Ctx, require
from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Application, Environment, Project, TestAccount, WorkerAgent
from ..auth.service import rate_limit
from . import ownership, service

router = APIRouter()
Role = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$")]


class EnvironmentFields(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    base_url: str = Field("", max_length=2000, description="Empty only for desktop and mobile applications")
    application_id: str | None = None
    allowed_hosts: list[str] = Field([], max_length=50, description="Extra hosts. The base URL's host is always added")
    is_production: bool = False
    allow_destructive: bool = False
    allow_security_active: bool = False
    allowed_apps: list[Annotated[str, Field(max_length=300)]] = Field([], max_length=20)
    agent_id: str | None = Field(None, description="Test through this local agent instead of the cloud")
    openapi_url: str | None = Field(None, max_length=2000)
    mask_selectors: list[Annotated[str, Field(max_length=300)]] = Field([], max_length=50)


class EnvironmentIn(EnvironmentFields):
    authorization_confirmed: bool = Field(
        False, description="You may run intrusive security tests against this application. "
        "Required to turn on allow_security_active")


class EnvironmentPatch(BaseModel):
    """Only the fields that are sent change."""

    name: str | None = Field(None, min_length=1, max_length=80)
    base_url: str | None = Field(None, max_length=2000)
    application_id: str | None = None
    allowed_hosts: list[str] | None = Field(None, max_length=50)
    is_production: bool | None = None
    allow_destructive: bool | None = None
    allow_security_active: bool | None = None
    allowed_apps: list[Annotated[str, Field(max_length=300)]] | None = Field(None, max_length=20)
    agent_id: str | None = None
    openapi_url: str | None = Field(None, max_length=2000)
    mask_selectors: list[Annotated[str, Field(max_length=300)]] | None = Field(None, max_length=50)
    authorization_confirmed: bool = False


class EnvironmentOut(EnvironmentFields):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    state: str
    state_detail: str
    created_at: datetime


class OwnershipOut(BaseModel):
    needed: bool = Field(description="False for addresses that only your own computers can reach")
    proven: bool = Field(description="While false, OmniQA only looks at this site: no forms, no security or load tests")
    host: str
    method: str = Field("", description="file or dns")
    verified_at: datetime | None = None
    file_url: str = Field("", description="Put `value` at this address")
    txt_name: str = Field("", description="Or create a TXT record with this name and `value`. It covers subdomains as well")
    value: str = ""


class LoginRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_url: str | None = Field(None, max_length=2000)
    username_selector: str | None = Field(None, max_length=300)
    password_selector: str | None = Field(None, max_length=300)
    submit_selector: str | None = Field(None, max_length=300)
    api_login_url: str | None = Field(None, max_length=2000)
    api_token_path: str | None = Field(None, max_length=200)


class AccountIn(BaseModel):
    role: Role
    username: str = Field(min_length=1, max_length=300, repr=False)
    password: str = Field(min_length=1, max_length=1000, repr=False)
    login: LoginRecipe = LoginRecipe()


class AccountOut(BaseModel):
    """The username and password are write-only."""

    model_config = ConfigDict(from_attributes=True)
    id: str
    role: str
    login: LoginRecipe
    updated_at: datetime


class ApiSpecificationIn(BaseModel):
    environment_id: str
    url: str = Field(max_length=2000)


class CheckOut(BaseModel):
    job_id: str
    state: str


def _apply(ctx: Ctx, env: Environment, new: EnvironmentFields, *, confirmed: bool, creating: bool) -> None:
    """Validate the complete new configuration against the old one, then store it."""
    was_production = bool(not creating and env.is_production)
    if new.application_id and ctx.get(Application, new.application_id).project_id != env.project_id:
        raise NotFound("Application not found")
    if new.agent_id and ctx.get(WorkerAgent, new.agent_id).revoked_at:
        raise Conflict("This local agent was revoked.")
    if not new.base_url and not new.allowed_apps:
        raise Invalid("Add a base URL, or the desktop or mobile apps to test.")
    via_agent = bool(new.agent_id)
    values = new.model_dump(include=set(EnvironmentFields.model_fields))
    hosts = list(new.allowed_hosts)
    if new.base_url:
        values["base_url"] = service.check_url(new.base_url, via_agent=via_agent)
        hosts.append(service.host_of(values["base_url"]))
    if new.openapi_url:
        values["openapi_url"] = service.check_url(new.openapi_url, via_agent=via_agent)
    values["allowed_hosts"] = service.check_hosts(hosts, via_agent=via_agent)
    if new.openapi_url and service.host_of(values["openapi_url"]) not in values["allowed_hosts"]:
        raise Invalid("Add the API specification's host to the allowed hosts.")

    turned_on = {f for f in ("allow_destructive", "allow_security_active")
                 if getattr(new, f) and (creating or not getattr(env, f))}
    # Removing the production mark also removes the approval that production runs need.
    if (was_production and not new.is_production) or (
            new.is_production and new.allow_destructive and ("allow_destructive" in turned_on or not was_production)):
        ctx.need("runs:approve_sensitive")
    if "allow_security_active" in turned_on:
        ctx.need("security:manage")
        if not confirmed:
            raise Forbidden("Confirm that you are allowed to run security tests against this application.",
                            code="authorization_required")
    if creating or values["base_url"] != env.base_url or new.agent_id != env.agent_id:
        env.state, env.state_detail = "not_connected", ""
    if not creating and new.allow_security_active and values["allowed_hosts"] != env.allowed_hosts:
        ctx.need("security:manage")  # the earlier confirmation covered other hosts
    for k, v in values.items():
        setattr(env, k, v)


@router.get("/projects/{project_id}/environments", response_model=PageOut[EnvironmentOut])
def list_environments(project_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    return paginate(ctx.db, select(Environment).where(Environment.project_id == project.id), Environment, page,
                    EnvironmentOut.model_validate)


@router.post("/projects/{project_id}/environments", response_model=EnvironmentOut, status_code=201)
def create_environment(project_id: str, body: EnvironmentIn,
                       ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    project = ctx.get(Project, project_id)
    row = Environment(organization_id=ctx.org_id, project_id=project.id)
    _apply(ctx, row, body, confirmed=body.authorization_confirmed, creating=True)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("environment.created", "environment", row.id, project_id=project.id, base_url=row.base_url,
              allow_destructive=row.allow_destructive, allow_security_active=row.allow_security_active,
              authorization_confirmed=body.authorization_confirmed)
    return row


@router.get("/environments/{environment_id}", response_model=EnvironmentOut)
def get_environment(environment_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    return ctx.get(Environment, environment_id)


@router.patch("/environments/{environment_id}", response_model=EnvironmentOut)
def update_environment(environment_id: str, body: EnvironmentPatch,
                       ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(Environment, environment_id)
    sent = body.model_dump(exclude_unset=True, exclude={"authorization_confirmed"})
    current = {f: getattr(row, f) for f in EnvironmentFields.model_fields}
    nullable = {"application_id", "agent_id", "openapi_url"}
    new = EnvironmentFields.model_validate(current | {k: v for k, v in sent.items() if v is not None or k in nullable})
    _apply(ctx, row, new, confirmed=body.authorization_confirmed, creating=False)
    ctx.audit("environment.updated", "environment", row.id, project_id=row.project_id, changed=sorted(sent),
              authorization_confirmed=body.authorization_confirmed)
    return row


@router.delete("/environments/{environment_id}", status_code=204)
def delete_environment(environment_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(Environment, environment_id)
    ctx.audit("environment.deleted", "environment", row.id, project_id=row.project_id, name=row.name)
    ctx.db.delete(row)


@router.post("/environments/{environment_id}/check", response_model=CheckOut, status_code=202)
def check_environment(environment_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(Environment, environment_id)
    if not row.base_url:
        raise Invalid("This environment has no URL to check.")
    job = service.start_check(ctx.db, row)
    ctx.audit("environment.check_started", "environment", row.id, project_id=row.project_id)
    return CheckOut(job_id=job.id, state=row.state)


def _ownership(ctx: Ctx, env: Environment, *, create: bool) -> OwnershipOut:
    from ..sso.service import txt_name

    host = ownership.site(env)
    if not host or not get_settings().require_site_proof:
        return OwnershipOut(needed=False, proven=True, host=host)
    if found := ownership.find(ctx.db, env):
        return OwnershipOut(needed=True, proven=True, host=host, method=found.method, verified_at=found.verified_at)
    if not create:
        return OwnershipOut(needed=True, proven=False, host=host)
    row = ownership.challenge(ctx.db, env)
    return OwnershipOut(needed=True, proven=False, host=host, file_url=f"https://{host}{ownership.PATH}", txt_name=txt_name(host),
                        value=ownership.value(row))


@router.get("/environments/{environment_id}/ownership")
def get_ownership(environment_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> OwnershipOut:
    """Whether the site is proven to be yours."""
    return _ownership(ctx, ctx.get(Environment, environment_id), create=False)


@router.post("/environments/{environment_id}/ownership")
def start_ownership(environment_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]) -> OwnershipOut:
    """What to put on the site or into its DNS."""
    return _ownership(ctx, ctx.get(Environment, environment_id), create=True)


@router.post("/environments/{environment_id}/ownership/verify")
def verify_ownership(environment_id: str, ctx: Annotated[Ctx, Depends(require("environments:manage"))]) -> OwnershipOut:
    env = ctx.get(Environment, environment_id)
    rate_limit("site-verify", ctx.org_id, limit=30, window_seconds=900)
    if ownership.site(env) and not ownership.proven(env):
        row = ownership.challenge(ctx.db, env)
        wanted = ownership.value(row)
        ctx.db.commit()  # nothing stays locked during the lookups
        ownership.accept(row, ownership.look(row.host, wanted))
        ctx.audit("site.verified", "environment", env.id, project_id=env.project_id, host=row.host, method=row.method)
        ctx.db.flush()
    return _ownership(ctx, env, create=False)


@router.post("/projects/{project_id}/api-specifications", response_model=EnvironmentOut)
def set_api_specification(project_id: str, body: ApiSpecificationIn,
                          ctx: Annotated[Ctx, Depends(require("environments:manage"))]):
    row = ctx.get(Environment, body.environment_id)
    if row.project_id != project_id:
        raise NotFound("Environment not found")
    return update_environment(row.id, EnvironmentPatch(openapi_url=body.url), ctx)


# ---------------------------------------------------------------- test accounts
@router.get("/environments/{environment_id}/accounts", response_model=PageOut[AccountOut])
def list_accounts(environment_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    env = ctx.get(Environment, environment_id)
    return paginate(ctx.db, select(TestAccount).where(TestAccount.environment_id == env.id), TestAccount, page,
                    AccountOut.model_validate)


@router.post("/environments/{environment_id}/accounts", response_model=AccountOut)
def put_account(environment_id: str, body: AccountIn,
                ctx: Annotated[Ctx, Depends(require("credentials:manage"))]):
    """Stores the account of a role, or replaces it."""
    env, role = ctx.get(Environment, environment_id), body.role
    if role == "guest":
        raise Invalid("'guest' means signed out, so it has no account.")
    for url in (body.login.login_url, body.login.api_login_url):
        # Credentials must only ever be typed into the application they belong to.
        if url and not url.startswith("/"):
            if service.host_of(service.check_url(url, via_agent=bool(env.agent_id))) not in env.allowed_hosts:
                raise Invalid("The login URL must be on one of the environment's allowed hosts.")
        elif url and url.startswith(("//", "/\\")):
            raise Invalid("Use a path such as /login, or a full URL.")
    row = service.put_account(ctx.db, env, role, body.username, body.password, body.login.model_dump(exclude_none=True))
    ctx.audit("credential.stored", "test_account", row.id, project_id=env.project_id, environment_id=env.id, role=role)
    return row


@router.delete("/environments/{environment_id}/accounts/{account_id}", status_code=204)
def delete_account(environment_id: str, account_id: str, ctx: Annotated[Ctx, Depends(require("credentials:manage"))]):
    env = ctx.get(Environment, environment_id)
    row = ctx.get(TestAccount, account_id)
    if row.environment_id != env.id:
        raise NotFound("Test account not found")
    ctx.audit("credential.deleted", "test_account", row.id, project_id=env.project_id, environment_id=env.id, role=row.role)
    ctx.db.delete(row)
