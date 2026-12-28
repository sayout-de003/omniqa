import secrets
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator
from sqlalchemy import func, select

from ...core.client_ip import client_ip
from ...core.config import get_settings
from ...core.context import SESSION_COOKIE, Ctx, organization_policies, require
from ...core.crypto import encrypt
from ...core.errors import Conflict, Invalid, NotFound
from ...core.ids import new_id
from ...core.pagination import Page, PageOut, paginate
from ...core.permissions import PERMISSIONS
from ...core.tenancy import system_session
from ...db.models import SsoConnection, SsoIdentity, User, VerifiedDomain
from ..auth.router import set_session_cookie
from ..auth.service import rate_limit
from ..members.service import assignable_role, require_covers
from ..notifications.safe_http import check_target
from ..usage.service import lock, require_feature
from . import saml, service
from .errors import SsoError

router = APIRouter()
Manager = Annotated[Ctx, Depends(require("org:manage"))]
ORG = "/organizations/{organization_id}"


def owner_only(ctx: Ctx, feature: str = "sso") -> None:
    """Whoever controls sign-in can become any member, the owner included. So it takes everything an owner may do."""
    ctx.need_person()
    require_covers(ctx, PERMISSIONS)
    require_feature(ctx.db, ctx.org_id, feature)


# ---------------------------------------------------------------- domains
class DomainIn(BaseModel):
    domain: str = Field(max_length=253, examples=["example.com"])


class DomainOut(BaseModel):
    id: str
    domain: str
    verified_at: datetime | None
    txt_name: str = Field(description="Create a TXT record with this name")
    txt_value: str = Field(description="... and this value")


def _domain(row: VerifiedDomain) -> DomainOut:
    return DomainOut(id=row.id, domain=row.domain, verified_at=row.verified_at, txt_name=service.txt_name(row.domain),
                     txt_value=service.txt_value(row))


@router.get(ORG + "/domains", response_model=PageOut[DomainOut])
def list_domains(organization_id: str, page: Page, ctx: Manager):
    return paginate(ctx.db, select(VerifiedDomain).where(VerifiedDomain.organization_id == ctx.org_id), VerifiedDomain,
                    page, _domain)


@router.post(ORG + "/domains", response_model=DomainOut, status_code=201)
def add_domain(organization_id: str, body: DomainIn, ctx: Manager):
    owner_only(ctx)
    domain = service.normalize_domain(body.domain)
    lock(ctx.db, ctx.org_id, "sso")
    mine = select(VerifiedDomain).where(VerifiedDomain.organization_id == ctx.org_id)
    if ctx.db.scalar(mine.where(VerifiedDomain.domain == domain)):
        raise Conflict("This domain is already in the list.")
    if ctx.db.scalar(select(func.count()).select_from(mine.subquery())) >= 50:
        raise Conflict("An organization can have 50 domains.")
    row = VerifiedDomain(organization_id=ctx.org_id, domain=domain, challenge=secrets.token_urlsafe(32))
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("sso.domain_added", "domain", row.id, domain=domain)
    return _domain(row)


@router.post(ORG + "/domains/{domain_id}/verify", response_model=DomainOut)
def verify_domain(organization_id: str, domain_id: str, ctx: Manager):
    owner_only(ctx)
    rate_limit("domain-verify", ctx.org_id, limit=30, window_seconds=900)
    row = ctx.get(VerifiedDomain, domain_id)
    ctx.db.commit()  # do not hold a transaction open during the DNS lookup
    service.verify_domain(ctx.org_id, row.id)
    ctx.db.refresh(row)
    ctx.audit("sso.domain_verified", "domain", row.id, domain=row.domain)
    return _domain(row)


@router.delete(ORG + "/domains/{domain_id}", status_code=204)
def remove_domain(organization_id: str, domain_id: str, ctx: Manager):
    """People who already signed in through SSO keep doing so. New ones from this domain cannot."""
    owner_only(ctx)
    row = ctx.get(VerifiedDomain, domain_id)
    ctx.audit("sso.domain_removed", "domain", row.id, domain=row.domain)
    ctx.db.delete(row)


# ---------------------------------------------------------------- connections
class OidcConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    issuer: str = Field(max_length=500, description="Exactly as the provider writes it, https://...")
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str = Field(min_length=1, max_length=1000, repr=False, description="Write-only")
    trust_unverified_email: bool = Field(False, description="For providers that never send email_verified, such as Microsoft "
                                         "Entra ID. Only if nobody but your administrators can change email addresses there")


class SamlConfig(BaseModel):
    """Either the provider's metadata, or the three values from it."""

    model_config = ConfigDict(extra="forbid")
    metadata_xml: str | None = Field(None, max_length=400_000)
    entity_id: str | None = Field(None, max_length=1000)
    sso_url: str | None = Field(None, max_length=2000, description="HTTP-Redirect binding")
    certificates: list[Annotated[str, Field(max_length=20_000)]] | None = Field(None, max_length=5)
    email_attribute: str | None = Field(None, max_length=300, description="Default: the usual names, then the NameID")

    @model_validator(mode="after")
    def _one(self):
        if not self.metadata_xml and not (self.entity_id and self.sso_url and self.certificates):
            raise ValueError("Give metadata_xml, or entity_id, sso_url and certificates")
        return self


class ConnectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    default_role_id: str = Field(description="For people who join through this connection. Not the owner role")
    jit: bool = Field(True, description="Add people from the verified domains at their first sign-in")
    oidc: OidcConfig | None = None
    saml: SamlConfig | None = None

    @model_validator(mode="after")
    def _one(self):
        if (self.oidc is None) == (self.saml is None):
            raise ValueError("Give either oidc or saml")
        return self


class ConnectionPatch(BaseModel):
    """The issuer and the client id cannot change: people are matched by an id that only means something there.
    Create a new connection instead."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, min_length=1, max_length=80)
    default_role_id: str | None = None
    jit: bool | None = None
    enabled: bool | None = Field(None, description="Needs a successful test first. One connection at a time")
    client_secret: str | None = Field(None, min_length=1, max_length=1000, repr=False)
    trust_unverified_email: bool | None = None
    sso_url: str | None = Field(None, max_length=2000)
    certificates: list[Annotated[str, Field(max_length=20_000)]] | None = Field(None, min_length=1, max_length=5)
    email_attribute: str | None = Field(None, max_length=300)


class ConnectionOut(BaseModel):
    id: str
    name: str
    protocol: str
    issuer: str
    enabled: bool
    jit: bool
    default_role_id: str
    tested_at: datetime | None
    last_error: str
    config: dict[str, Any] = Field(description="Settings without secrets")
    setup: dict[str, str] = Field(description="Values to enter at the identity provider")


class RedirectOut(BaseModel):
    redirect_url: str = Field(description="Send the browser there with a normal navigation")


class IdentityOut(BaseModel):
    id: str
    user_id: str
    email: str
    subject: str
    last_login_at: datetime | None


def _out(c: SsoConnection) -> ConnectionOut:
    if c.protocol == "oidc":
        setup = {"redirect_uri": f"{service.callback_base()}/oidc/{c.id}/callback"}
    else:
        sp = service.saml_sp(c.id)
        setup = {"entity_id": sp.entity_id, "acs_url": sp.acs_url, "metadata_url": f"{sp.entity_id}/metadata"}
    return ConnectionOut(**{k: getattr(c, k) for k in ConnectionOut.model_fields if k != "setup"}, setup=setup)


def starting_role(ctx: Ctx, role_id: str) -> str:
    role = assignable_role(ctx, role_id)
    if role.key == "owner":
        raise Invalid("New members cannot start as owners. Choose another role.", code="owner_role")
    return role.id


@router.get(ORG + "/sso/connections", response_model=PageOut[ConnectionOut])
def list_connections(organization_id: str, page: Page, ctx: Manager):
    return paginate(ctx.db, select(SsoConnection).where(SsoConnection.organization_id == ctx.org_id), SsoConnection, page,
                    _out)


@router.post(ORG + "/sso/connections", response_model=ConnectionOut, status_code=201)
def create_connection(organization_id: str, body: ConnectionIn, ctx: Manager):
    owner_only(ctx)
    row = SsoConnection(id=new_id("sso"), organization_id=ctx.org_id, name=body.name.strip(), jit=body.jit,
                        default_role_id=starting_role(ctx, body.default_role_id))
    if body.oidc:
        check_target(body.oidc.issuer)
        row.protocol, row.issuer = "oidc", body.oidc.issuer
        row.config = body.oidc.model_dump(include={"client_id", "trust_unverified_email"})
        row.secret = encrypt(ctx.org_id, f"sso:{row.id}", body.oidc.client_secret)
    else:
        s = body.saml
        given = saml.read_metadata(s.metadata_xml) if s.metadata_xml else \
            saml.IdP(s.entity_id, s.sso_url, tuple(s.certificates))
        idp, expires = saml.check_idp(given)
        row.protocol, row.issuer = "saml", idp.entity_id
        row.config = {"sso_url": idp.sso_url, "certificates": list(idp.certificates), "email_attribute": s.email_attribute,
                      "certificate_expires_at": expires.isoformat()}
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("sso.connection_created", "sso_connection", row.id, protocol=row.protocol, issuer=row.issuer)
    return _out(row)


@router.patch(ORG + "/sso/connections/{connection_id}", response_model=ConnectionOut)
def update_connection(organization_id: str, connection_id: str, body: ConnectionPatch, ctx: Manager):
    owner_only(ctx)
    lock(ctx.db, ctx.org_id, "sso")
    row = ctx.get(SsoConnection, connection_id)
    oidc_only, saml_only = {"client_secret", "trust_unverified_email"}, {"sso_url", "certificates", "email_attribute"}
    wrong = body.model_fields_set & (saml_only if row.protocol == "oidc" else oidc_only)
    if wrong:
        raise Invalid("These settings do not belong to this kind of connection.", details={"fields": sorted(wrong)})
    if body.name is not None:
        row.name = body.name.strip()
    if body.default_role_id is not None:
        row.default_role_id = starting_role(ctx, body.default_role_id)
    if body.jit is not None:
        row.jit = body.jit
    if body.client_secret is not None:
        row.secret = encrypt(ctx.org_id, f"sso:{row.id}", body.client_secret)
    if body.trust_unverified_email is not None:
        row.config = row.config | {"trust_unverified_email": body.trust_unverified_email}
    if body.model_fields_set & saml_only:
        idp, expires = saml.check_idp(saml.IdP(row.issuer, body.sso_url or row.config["sso_url"],
                                               tuple(body.certificates or row.config["certificates"])))
        attribute = body.email_attribute if "email_attribute" in body.model_fields_set else row.config["email_attribute"]
        row.config = {"sso_url": idp.sso_url, "certificates": list(idp.certificates), "email_attribute": attribute,
                      "certificate_expires_at": expires.isoformat()}
    if body.enabled is True and not row.enabled:
        if not row.tested_at:
            raise Conflict("Test the connection first.", code="not_tested")
        if ctx.db.scalar(select(SsoConnection.id).where(SsoConnection.organization_id == ctx.org_id, SsoConnection.enabled)):
            raise Conflict("Another connection is on. Turn it off first.")
        row.enabled = True
    elif body.enabled is False and row.enabled:
        _not_while_required(ctx)
        row.enabled = False
    ctx.audit("sso.connection_updated", "sso_connection", row.id, changed=sorted(body.model_fields_set), enabled=row.enabled)
    return _out(row)


def _not_while_required(ctx: Ctx) -> None:
    if organization_policies(ctx).sso_required:
        raise Conflict("Members have to use single sign-on. Turn that policy off first.", code="sso_required")


@router.delete(ORG + "/sso/connections/{connection_id}", status_code=204)
def delete_connection(organization_id: str, connection_id: str, ctx: Manager):
    owner_only(ctx)
    row = ctx.get(SsoConnection, connection_id)
    if row.enabled:
        _not_while_required(ctx)
    ctx.audit("sso.connection_deleted", "sso_connection", row.id, issuer=row.issuer)
    ctx.db.delete(row)


@router.post(ORG + "/sso/connections/{connection_id}/test", response_model=RedirectOut)
def test_connection(organization_id: str, connection_id: str, response: Response, ctx: Manager):
    """Runs a whole sign-in without starting a session. The browser comes back to /settings/organization."""
    owner_only(ctx)
    row = ctx.get(SsoConnection, connection_id)
    ctx.audit("sso.connection_test_started", "sso_connection", row.id)
    ctx.db.commit()  # the flow is written by another database session
    url, browser = service.begin(row.id, redirect_to="/settings/organization", test_by=ctx.principal.user_id)
    _flow_cookie(response, browser)
    return RedirectOut(redirect_url=url)


@router.get(ORG + "/sso/connections/{connection_id}/identities", response_model=PageOut[IdentityOut])
def list_identities(organization_id: str, connection_id: str, page: Page, ctx: Manager):
    row = ctx.get(SsoConnection, connection_id)
    emails: dict[str, str] = {}
    q = select(SsoIdentity).where(SsoIdentity.connection_id == row.id)
    ids = select(SsoIdentity.user_id).where(SsoIdentity.connection_id == row.id)
    emails.update(ctx.db.execute(select(User.id, User.email).where(User.id.in_(ids))).tuples())
    return paginate(ctx.db, q, SsoIdentity, page, lambda i: IdentityOut(
        id=i.id, user_id=i.user_id, email=emails.get(i.user_id, ""), subject=i.subject, last_login_at=i.last_login_at))


@router.delete(ORG + "/sso/connections/{connection_id}/identities/{identity_id}", status_code=204)
def unlink_identity(organization_id: str, connection_id: str, identity_id: str, ctx: Manager):
    """For a person who got a new account at the identity provider. The next sign-in links again by email."""
    owner_only(ctx)
    row = ctx.get(SsoIdentity, identity_id)
    if row.connection_id != connection_id:
        raise NotFound("SsoIdentity not found")
    ctx.audit("sso.identity_unlinked", "user", row.user_id, connection_id=connection_id)
    ctx.db.delete(row)


# ---------------------------------------------------------------- signing in
class StartIn(BaseModel):
    email: EmailStr | None = None
    organization: str | None = Field(None, max_length=80, description="The organization's slug, instead of an email")
    redirect_to: str = Field("/", max_length=400, description="Path on the dashboard")
    reauthenticate: bool = Field(False, description="Ask the provider to check the person again, before a sensitive action")

    @model_validator(mode="after")
    def _one(self):
        if (self.email is None) == (self.organization is None):
            raise ValueError("Give either email or organization")
        return self


def _flow_cookie(response: Response, browser: str) -> None:
    response.set_cookie(service.FLOW_COOKIE, browser, max_age=service.FLOW_MINUTES * 60, httponly=True, samesite="lax",
                        secure=get_settings().dashboard_url.startswith("https://"), path=service.API)


def _to_dashboard(path: str) -> RedirectResponse:
    response = RedirectResponse(get_settings().dashboard_url.rstrip("/") + path, 303)
    response.headers["Cache-Control"] = "no-store"
    return response


def _refused(e: SsoError, state: str) -> RedirectResponse:
    """The browser learns the code only. The reason is in the connection's last_error, where a test leads back to."""
    tested = service.tested_connection(state)
    response = _to_dashboard("/settings/organization?" + urlencode({"sso_test": "failed", "connection": tested}) if tested
                             else "/login?" + urlencode({"sso_error": e.code}))
    response.delete_cookie(service.FLOW_COOKIE, path=service.API)
    return response


@router.post("/auth/sso/start", response_model=RedirectOut)
def start(body: StartIn, request: Request, response: Response):
    rate_limit("sso-start", client_ip(request), limit=60, window_seconds=300)
    with system_session() as db:
        connection = service.find_connection(db, email=body.email, organization=body.organization)
    url, browser = service.begin(connection.id, redirect_to=body.redirect_to, login_hint=body.email,
                                 reauthenticate=body.reauthenticate)
    _flow_cookie(response, browser)
    return RedirectOut(redirect_url=url)


def _finish(request: Request, state: str) -> RedirectResponse:
    token, path = service.finish(state, request.cookies.get(service.FLOW_COOKIE, ""), ip=client_ip(request),
                                 user_agent=request.headers.get("user-agent", ""),
                                 old_session=request.cookies.get(SESSION_COOKIE, ""))
    response = _to_dashboard(path)
    response.delete_cookie(service.FLOW_COOKIE, path=service.API)
    if token:
        set_session_cookie(response, token)
    return response


@router.get("/auth/sso/oidc/{connection_id}/callback", include_in_schema=False)
def oidc_callback(connection_id: str, request: Request, state: Annotated[str, Query(max_length=200)] = "",
                  code: Annotated[str, Query(max_length=4000)] = "", iss: Annotated[str | None, Query(max_length=1000)] = None,
                  error: Annotated[str, Query(max_length=200)] = ""):
    rate_limit("sso-callback", client_ip(request), limit=100, window_seconds=300)
    try:
        service.answer_oidc(connection_id, state=state, code=code, iss=iss, error=error,
                            browser=request.cookies.get(service.FLOW_COOKIE, ""))
        return _finish(request, state)
    except SsoError as e:
        return _refused(e, state)


@router.post("/auth/sso/saml/{connection_id}/acs", include_in_schema=False)
def saml_acs(connection_id: str, request: Request, SAMLResponse: Annotated[str, Form()] = "",
             RelayState: Annotated[str, Form(max_length=200)] = ""):
    rate_limit("sso-callback", client_ip(request), limit=100, window_seconds=300)
    try:
        service.answer_saml(connection_id, state=RelayState, response=SAMLResponse)
    except SsoError as e:
        return _refused(e, RelayState)
    return _to_dashboard(f"{service.API}/complete?" + urlencode({"state": RelayState}))


@router.get("/auth/sso/complete", include_in_schema=False)
def complete(request: Request, state: Annotated[str, Query(max_length=200)] = ""):
    try:
        return _finish(request, state)
    except SsoError as e:
        return _refused(e, state)


@router.get("/auth/sso/saml/{connection_id}/metadata", response_class=Response)
def saml_metadata(connection_id: Annotated[str, Field(pattern=r"^sso_[0-9a-z]{26}$")]):
    """Public, as identity providers fetch it. The same for every id, so it does not show which connections exist."""
    return Response(saml.sp_metadata(service.saml_sp(connection_id)), media_type="application/samlmetadata+xml")
