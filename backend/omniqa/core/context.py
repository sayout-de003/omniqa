"""Request authentication and authorisation.

    @router.get("/projects")
    def list_projects(ctx: Annotated[Ctx, Depends(require("projects:read"))]): ctx.db.scalars(...)

`ctx.db` is a tenant session, committed when the handler returns and before the response is sent. The
organisation comes from the {organization_id} path parameter, else the API key, else X-Organization-Id. The
organisation's own access rules (core/policies.py) are applied here, so every handler with a `Ctx` obeys them.
Cookie-authenticated writes also need the header `X-OmniQA-CSRF: 1`.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import ApiKey, AuditEvent, Membership, Organization, Role, User, UserSession
from .client_ip import client_ip
from .crypto import hash_token
from .errors import Forbidden, NotFound, Unauthenticated
from .policies import Policies, enforce
from .tenancy import open_tenant_session, system_session

SESSION_COOKIE = "omniqa_session"
CSRF_HEADER = "x-omniqa-csrf"
STEP_UP = timedelta(minutes=15)


@dataclass
class Principal:
    kind: str  # user | api_key
    id: str
    user_id: str | None = None
    email: str | None = None
    org_id: str | None = None  # fixed for API keys
    scopes: set[str] | None = None  # API key scopes; None = not limited
    ip: str = ""
    # People only:
    session_id: str | None = None
    method: str = ""  # password | sso
    limited_to_org_id: str | None = None  # set for SSO sessions
    signed_in_at: datetime | None = None
    mfa_at: datetime | None = None
    step_up_at: datetime | None = None


def need_step_up(p: Principal) -> None:
    """For sensitive actions. An API key is its own credential and cannot confirm anything."""
    if p.kind == "user" and (p.step_up_at is None or datetime.now(UTC) - p.step_up_at > STEP_UP):
        raise Forbidden("Confirm that it is you, then try again.", code="step_up_required", details={"method": p.method})


@dataclass
class Ctx:
    org_id: str
    principal: Principal
    permissions: set[str]
    db: Session
    request_id: str = ""
    ip: str = ""

    def need(self, permission: str) -> None:
        if permission not in self.permissions:
            raise Forbidden(f"Missing permission {permission}")

    def need_person(self) -> None:
        """For settings that decide who gets in: a signed-in person who proved who they are in the last minutes."""
        if self.principal.kind != "user":
            raise Forbidden("Sign in as a person to do this. API keys cannot.", code="person_required")
        self.need_step_up()

    def need_step_up(self) -> None:
        need_step_up(self.principal)

    def audit(self, action: str, target_type: str = "", target_id: str = "", **data: Any) -> None:
        self.db.add(AuditEvent(
            organization_id=self.org_id, actor_type=self.principal.kind, actor_id=self.principal.id,
            action=action, target_type=target_type, target_id=target_id, data=data,
            ip=self.ip, request_id=self.request_id,
        ))

    def get(self, model: type, id_: str) -> Any:
        """Fetch a tenant-owned row or 404. Filters by organisation as well as relying on RLS."""
        row = self.db.scalar(select(model).where(model.id == id_, model.organization_id == self.org_id))
        if row is None:
            raise NotFound(f"{model.__name__} not found")
        return row


def authenticate(request: Request) -> Principal:
    now = datetime.now(UTC)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        with system_session() as db:
            k = db.scalar(select(ApiKey).where(ApiKey.token_hash == hash_token(auth[7:].strip())))
            if not k or k.revoked_at or (k.expires_at and k.expires_at < now):
                raise Unauthenticated("Invalid API key")
            k.last_used_at = now
            return Principal("api_key", k.id, user_id=k.created_by, org_id=k.organization_id, scopes=set(k.scopes),
                             ip=client_ip(request))
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise Unauthenticated("Sign in to continue")
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "1":
        raise Forbidden("Missing CSRF header", code="csrf")
    with system_session() as db:
        row = db.execute(
            select(UserSession, User).join(User, User.id == UserSession.user_id)
            .where(UserSession.token_hash == hash_token(token))
        ).first()
        if not row or row[0].revoked_at or row[0].expires_at < now or row[1].disabled_at:
            raise Unauthenticated("Your session has ended. Sign in again.")
        s = row[0]
        return Principal("user", row[1].id, user_id=row[1].id, email=row[1].email, session_id=s.id, method=s.method,
                         limited_to_org_id=s.limited_to_org_id, signed_in_at=s.created_at, mfa_at=s.mfa_at,
                         step_up_at=s.step_up_at, ip=client_ip(request))


def _permissions(p: Principal, org_id: str) -> set[str]:
    if (p.kind == "api_key" and p.org_id != org_id) or p.limited_to_org_id not in (None, org_id):
        raise NotFound("Organization not found")
    with system_session() as db:
        row = db.execute(
            select(Role.permissions, Role.key, Organization.settings).join(Membership, Membership.role_id == Role.id)
            .join(Organization, Organization.id == Membership.organization_id)
            .where(Membership.user_id == p.user_id, Membership.organization_id == org_id,
                   Organization.deleted_at.is_(None))
        ).first()
    if row is None:  # not a member, or the key's creator has left
        raise NotFound("Organization not found")
    granted, role, settings = row
    enforce(Policies.of(settings), p, role, p.ip)
    return set(granted) if p.scopes is None else set(granted) & p.scopes


def context(request: Request, principal: Principal = Depends(authenticate)) -> Iterator[Ctx]:
    org_id = (request.path_params.get("organization_id") or principal.org_id
              or request.headers.get("x-organization-id"))
    if not org_id:
        raise Forbidden("Choose an organization (X-Organization-Id)", code="organization_required")
    perms = _permissions(principal, org_id)
    db = open_tenant_session(org_id)
    try:
        yield Ctx(org_id, principal, perms, db, getattr(request.state, "request_id", ""), principal.ip)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def organization_policies(ctx: Ctx) -> Policies:
    return Policies.of(ctx.db.scalar(select(Organization.settings).where(Organization.id == ctx.org_id)))


def require(*permissions: str):
    def dep(ctx: Ctx = Depends(context, scope="function")) -> Ctx:
        for p in permissions:
            ctx.need(p)
        return ctx

    return dep
