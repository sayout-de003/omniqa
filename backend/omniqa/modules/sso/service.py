"""Single sign-on: from the button to the session, and who may sign in as whom.

The rules that keep an identity provider inside its own organisation:
1. It can only speak for email domains that the organisation proved to own through DNS, or for people it has already
   signed in here (matched by its own subject, never by email again).
2. The session it leads to is valid in that organisation only (UserSession.limited_to_org_id). The person's password,
   second factors and other organisations stay out of reach, whoever controls the identity provider.
3. Someone who was removed from the organisation is not let in again just because the provider still knows them.
Everything here runs in a system session, because nobody is signed in yet. Every query names the organisation.
"""

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import dns.exception
import dns.resolver
import structlog
from email_validator import EmailNotValidError, validate_email
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.crypto import decrypt, encrypt, hash_token, new_token
from ...core.errors import AppError, Conflict, Invalid, LimitExceeded, NotFound, Unavailable
from ...core.ids import new_id
from ...core.tenancy import system_session
from ...db.models import (
    AuditEvent,
    Invitation,
    Membership,
    Organization,
    ScimUser,
    SsoConnection,
    SsoFlow,
    SsoIdentity,
    User,
    UserSession,
    VerifiedDomain,
    now,
)
from ..auth.service import claim_unverified, start_session
from ..members.service import holds_domain
from . import oidc, saml
from .errors import SsoError

log = structlog.get_logger()
FLOW_MINUTES = 10
FLOW_COOKIE = "omniqa_sso"
API = "/api/v1/auth/sso"
_DOMAIN = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+")
_PATH = re.compile(r"/(?![/\\])[A-Za-z0-9._~!$&'()*+,;=:@%/?-]{0,400}")


# ---------------------------------------------------------------- domains
def normalize_domain(value: str) -> str:
    try:
        domain = value.strip().rstrip(".").lower().encode("idna").decode()
    except UnicodeError:
        domain = ""
    if not _DOMAIN.fullmatch(domain) or len(domain) > 253 or domain.rpartition(".")[2].isdigit():
        raise Invalid("That is not a domain name. Use the part after the @ of your email addresses.")
    return domain


def txt_name(domain: str) -> str:
    return f"_omniqa-challenge.{domain}"


def txt_value(row: VerifiedDomain) -> str:
    return f"omniqa-verification={row.challenge}"


def _txt_records(domain: str) -> set[str]:
    """Raises Unavailable when DNS gives no clear answer, which is not the same as "no record"."""
    try:
        answer = dns.resolver.resolve(txt_name(domain), "TXT", lifetime=6)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return set()
    except dns.exception.DNSException:
        raise Unavailable("The DNS lookup failed. Try again in a minute.", code="dns_unavailable") from None
    return {b"".join(r.strings).decode("ascii", "replace").strip() for r in answer}


def verify_domain(org_id: str, domain_id: str) -> None:
    """Needs no open transaction of its own: the DNS lookups happen first."""
    with system_session() as db:
        row = db.scalar(select(VerifiedDomain).where(
            VerifiedDomain.id == domain_id, VerifiedDomain.organization_id == org_id))
        if row is None:
            raise NotFound("Domain not found")
        if row.verified_at:
            return
        holder = db.scalar(select(VerifiedDomain).where(
            VerifiedDomain.domain == row.domain, VerifiedDomain.verified_at.is_not(None)))
    records = _txt_records(row.domain)
    if txt_value(row) not in records:
        raise Conflict(f"No TXT record {txt_name(row.domain)} with the expected value was found yet. DNS changes can take "
                       "some hours.", code="domain_not_verified")
    if holder and txt_value(holder) in records:
        raise Conflict("Another organization on OmniQA has verified this domain.", code="domain_taken")
    with system_session() as db:
        if holder:  # the domain has a new owner, who removed the old record
            old = db.get(VerifiedDomain, holder.id)
            if old:
                old.verified_at = None
                db.add(AuditEvent(organization_id=old.organization_id, actor_type="system", actor_id="sso",
                                  action="sso.domain_lost", target_type="domain", target_id=old.id, data={"domain": old.domain}))
                db.flush()
        db.execute(update(VerifiedDomain).where(VerifiedDomain.id == row.id).values(verified_at=now()))


# ---------------------------------------------------------------- connections
def callback_base() -> str:
    return get_settings().dashboard_url.rstrip("/") + API  # the dashboard's origin proxies /api


def saml_sp(connection_id: str) -> saml.Sp:
    base = f"{callback_base()}/saml/{connection_id}"
    return saml.Sp(entity_id=base, acs_url=f"{base}/acs")


def saml_idp(c: SsoConnection) -> saml.IdP:
    return saml.IdP(c.issuer, c.config["sso_url"], tuple(c.config["certificates"]), c.config.get("email_attribute"))


def oidc_client(c: SsoConnection) -> oidc.Client:
    return oidc.Client(c.config["client_id"], decrypt(c.organization_id, f"sso:{c.id}", c.secret),
                       f"{callback_base()}/oidc/{c.id}/callback", bool(c.config.get("trust_unverified_email")))


def find_connection(db: Session, *, email: str | None, organization: str | None) -> SsoConnection:
    q = (select(SsoConnection).join(Organization, Organization.id == SsoConnection.organization_id)
         .where(SsoConnection.enabled, Organization.deleted_at.is_(None)))
    if organization:
        q = q.where(Organization.slug == organization)
    else:
        q = q.join(VerifiedDomain, VerifiedDomain.organization_id == Organization.id).where(
            VerifiedDomain.domain == (email or "").rpartition("@")[2].lower(), VerifiedDomain.verified_at.is_not(None))
    found = db.scalar(q.limit(1))
    if found is None:
        raise NotFound("Single sign-on is not set up for this address. Sign in with your password.", code="sso_not_found")
    return found


# ---------------------------------------------------------------- the flow
def safe_path(path: str) -> str:
    """Only a path on our own dashboard: never another site."""
    return path if _PATH.fullmatch(path) else "/"


def begin(connection_id: str, *, redirect_to: str = "/", login_hint: str | None = None, reauthenticate: bool = False,
          test_by: str | None = None) -> tuple[str, str]:
    """(address to send the browser to, value of the flow cookie)"""
    with system_session() as db:
        c = db.get(SsoConnection, connection_id)
    state, state_hash = new_token("oqf")
    browser, browser_hash = new_token("oqb")
    nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    request_id = ""
    try:
        if c.protocol == "oidc":
            provider = oidc.discover(c.issuer)
            url = oidc.authorization_url(provider, oidc_client(c), state=state, nonce=nonce, verifier=verifier,
                                         login_hint=login_hint, reauthenticate=reauthenticate)
        else:
            request_id, url = saml.start(saml_sp(c.id), saml_idp(c), state, reauthenticate=reauthenticate)
    except SsoError as e:
        _record_error(c, e)
        raise Unavailable("Your organization's identity provider cannot be reached or is not set up correctly.",
                          code=e.code, details={"reason": e.message} if test_by else None) from None
    flow_id = new_id("ssof")
    with system_session() as db:
        db.execute(delete(SsoFlow).where(SsoFlow.connection_id == c.id, SsoFlow.expires_at < now() - timedelta(days=1)))
        db.add(SsoFlow(
            id=flow_id, organization_id=c.organization_id, connection_id=c.id, state_hash=state_hash,
            browser_hash=browser_hash, request_id=request_id, is_test=test_by is not None, started_by=test_by,
            secret=encrypt(c.organization_id, f"ssoflow:{flow_id}", f"{nonce} {verifier} {int(reauthenticate)}"),
            redirect_to=safe_path(redirect_to), expires_at=now() + timedelta(minutes=FLOW_MINUTES)))
    return url, browser


def _open_flow(db: Session, connection_id: str | None, state: str) -> tuple[SsoFlow, SsoConnection]:
    """Locks the flow. The connection in the address has to be the one that started it (no mix-up of providers)."""
    flow = db.scalar(select(SsoFlow).where(SsoFlow.state_hash == hash_token(state)).with_for_update())
    if flow is None or flow.expires_at < now() or flow.finished_at or (connection_id and flow.connection_id != connection_id):
        raise SsoError("expired", "The sign-in took too long, was already used, or did not start here.")
    return flow, db.get(SsoConnection, flow.connection_id)


def answer_oidc(connection_id: str, *, state: str, code: str, iss: str | None, error: str, browser: str) -> SsoFlow:
    with system_session() as db:
        flow, c = _open_flow(db, connection_id, state)
        if flow.answered_at or c.protocol != "oidc":
            raise SsoError("expired", "This sign-in was already used.")
        _same_browser(flow, browser)
        flow.answered_at = now()  # committed before the exchange: a code is tried once
    try:
        if iss is not None and iss != c.issuer:
            raise SsoError("invalid_response", "The answer comes from another identity provider.")
        if error or not code:
            raise SsoError("provider_refused", f"The identity provider refused the sign-in ({re.sub(r'[^a-z_]', '', error)[:60]}).")
        nonce, verifier, again = decrypt(c.organization_id, f"ssoflow:{flow.id}", flow.secret).split(" ")
        client = oidc_client(c)
        claims = oidc.claims_from_code(oidc.discover(c.issuer), client, code=code, nonce=nonce, verifier=verifier)
        at = claims.get("auth_time")
        answer = {"subject": claims["sub"], "email": claims.get("email"), "name": claims.get("name"),
                  "email_verified": claims.get("email_verified") in (True, "true") or client.trust_email,
                  "authenticated_at": datetime.fromtimestamp(at, UTC).isoformat() if type(at) is int and 0 < at < 2**33 else None}
        _check_fresh(flow, answer, again == "1")
    except SsoError as e:
        _record_error(c, e)
        raise
    _store(flow, answer)
    return flow


def answer_saml(connection_id: str, *, state: str, response: str) -> None:
    """The browser comes from another site with a POST, so it did not send its cookies. The checked answer waits in the
    flow until the redirect brings the browser back with them."""
    with system_session() as db:
        flow, c = _open_flow(db, connection_id, state)
        if flow.answered_at or c.protocol != "saml":
            raise SsoError("expired", "This sign-in was already used.")
        flow.answered_at = now()  # an assertion answers one request, and each request is answered once: no replay
    try:
        answer = saml.read_response(saml_sp(c.id), saml_idp(c), response, flow.request_id) | {"email_verified": True}
        _check_fresh(flow, answer, decrypt(c.organization_id, f"ssoflow:{flow.id}", flow.secret).endswith(" 1"))
    except SsoError as e:
        _record_error(c, e)
        raise
    _store(flow, answer)


def tested_connection(state: str) -> str | None:
    """The connection that an administrator is trying out with this flow; None for a real sign-in."""
    with system_session() as db:
        return db.scalar(select(SsoFlow.connection_id).where(SsoFlow.state_hash == hash_token(state), SsoFlow.is_test))


def _same_browser(flow: SsoFlow, browser: str) -> None:
    """Otherwise an attacker could send someone a link that signs them in to the attacker's account."""
    if not browser or hash_token(browser) != flow.browser_hash:
        raise SsoError("wrong_browser", "The sign-in started in another browser.")


def _check_fresh(flow: SsoFlow, answer: dict[str, Any], reauthenticate: bool) -> None:
    if reauthenticate:
        at = answer["authenticated_at"]
        if not at or datetime.fromisoformat(at) < flow.created_at - timedelta(seconds=60):
            raise SsoError("not_fresh", "The identity provider did not confirm that the person signed in again just now.")


def _store(flow: SsoFlow, answer: dict[str, Any]) -> None:
    with system_session() as db:
        db.get(SsoFlow, flow.id).claims = answer


def _record_error(c: SsoConnection, e: SsoError) -> None:
    log.warning("sso_failed", connection_id=c.id, code=e.code)
    with system_session() as db:
        db.execute(update(SsoConnection).where(SsoConnection.id == c.id).values(last_error=e.message[:500]))
        db.add(AuditEvent(organization_id=c.organization_id, actor_type="system", actor_id="sso", action="auth.sso_failed",
                          target_type="sso_connection", target_id=c.id, data={"code": e.code}))


def finish(state: str, browser: str, *, ip: str, user_agent: str, old_session: str) -> tuple[str | None, str]:
    """(session token, path on the dashboard). A test ends without a session."""
    with system_session() as db:
        flow, c = _open_flow(db, None, state)
        _same_browser(flow, browser)
        if not flow.claims:
            raise SsoError("expired", "The identity provider has not answered.")
        flow.finished_at = now()
        claims, flow.claims = flow.claims, None
    try:
        with system_session() as db:
            if flow.is_test:
                email = _checked_email(db, c, claims)
                db.execute(update(SsoConnection).where(SsoConnection.id == c.id).values(tested_at=now(), last_error=""))
                log.info("sso_test_passed", connection_id=c.id, has_email=bool(email))
                return None, f"/settings/organization?sso_test=ok&connection={c.id}"
            user = _person(db, c, claims)
            at = claims.get("authenticated_at")
            if old_session:  # signing in again replaces the session instead of leaving a second one
                db.execute(update(UserSession).where(
                    UserSession.token_hash == hash_token(old_session), UserSession.user_id == user.id,
                    UserSession.limited_to_org_id == c.organization_id).values(revoked_at=now()))
            token = start_session(db, user.id, ip=ip, user_agent=user_agent, sso_org_id=c.organization_id,
                                  proved_at=min(datetime.fromisoformat(at), now()) if at else None)
            db.add(AuditEvent(organization_id=c.organization_id, actor_type="user", actor_id=user.id, action="auth.login",
                              target_type="user", target_id=user.id, ip=ip, data={"method": "sso", "connection_id": c.id}))
            return token, flow.redirect_to
    except LimitExceeded as e:
        error = SsoError("plan_limit", e.message)
    except SsoError as e:
        error = e
    except AppError as e:
        error = SsoError("refused", e.message)
    _record_error(c, error)
    raise error


def _checked_email(db: Session, c: SsoConnection, claims: dict[str, Any]) -> str:
    raw = claims.get("email")
    try:
        email = validate_email(raw if isinstance(raw, str) else "", check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        raise SsoError("no_email", "The identity provider sent no usable email address.") from None
    if not claims.get("email_verified"):
        raise SsoError("email_not_verified", "The identity provider does not say that the email address is verified. If only "
                       "your administrators can change it there, turn on trust_unverified_email.")
    if not holds_domain(db, c.organization_id, email):
        raise SsoError("domain_not_verified", f"The domain {email.rpartition('@')[2]} is not verified for this organization.")
    return email


def _person(db: Session, c: SsoConnection, claims: dict[str, Any]) -> User:
    """Who this is. Creates the account or the membership when the rules at the top allow it."""
    from ..usage.service import lock

    org_id = c.organization_id
    current = db.scalar(select(SsoConnection.enabled).join(Organization, Organization.id == SsoConnection.organization_id)
                        .where(SsoConnection.id == c.id, Organization.deleted_at.is_(None)))
    if not current:
        raise SsoError("disabled", "The connection was turned off.")
    lock(db, org_id, "sso")
    known = db.scalar(select(SsoIdentity).where(
        SsoIdentity.connection_id == c.id, SsoIdentity.subject == claims["subject"], SsoIdentity.organization_id == org_id))
    if known:
        user = db.get(User, known.user_id)
        _check_active(db, org_id, user)
        if _membership(db, org_id, user.id) is None:
            invitation = _invitation(db, org_id, user.email)
            if invitation is None:
                raise SsoError("removed", "This person was removed from the organization. Invite them, or activate them "
                               "through provisioning, to let them in again.")
            _join(db, c, user, invitation)
        known.last_login_at = now()
        return user

    email = _checked_email(db, c, claims)
    user = db.scalar(select(User).where(User.email == email).with_for_update())
    if user is None:
        user = User(email=email, name=str(claims.get("name") or "")[:120], email_verified_at=now())
    else:
        _check_active(db, org_id, user)
        if db.scalar(select(SsoIdentity.id).where(SsoIdentity.connection_id == c.id, SsoIdentity.user_id == user.id)):
            raise SsoError("identity_conflict", f"The identity provider already uses another id for {email}. If the person got "
                           "a new account there, remove the old link first.")
    if not user.id or _membership(db, org_id, user.id) is None:
        invitation = _invitation(db, org_id, email)
        if not invitation and not c.jit:
            raise SsoError("not_a_member", f"{email} is not a member, and new members are not added automatically.")
        _join(db, c, user, invitation)
    db.add(SsoIdentity(organization_id=org_id, connection_id=c.id, user_id=user.id, subject=claims["subject"],
                       last_login_at=now()))
    db.flush()
    return user


def _invitation(db: Session, org_id: str, email: str) -> Invitation | None:
    return db.scalar(select(Invitation).where(
        Invitation.organization_id == org_id, Invitation.email == email, Invitation.accepted_at.is_(None),
        Invitation.revoked_at.is_(None), Invitation.expires_at > now()).limit(1).with_for_update())


def _join(db: Session, c: SsoConnection, user: User, invitation: Invitation | None) -> None:
    from ..usage.service import check_count_limit

    check_count_limit(db, c.organization_id, "members")
    db.add(user)
    db.flush()
    if holds_domain(db, c.organization_id, user.email):
        claim_unverified(db, user)
    role_id = invitation.role_id if invitation else c.default_role_id
    if invitation:
        invitation.accepted_at = now()
    db.add(Membership(organization_id=c.organization_id, user_id=user.id, role_id=role_id))
    db.add(AuditEvent(organization_id=c.organization_id, actor_type="user", actor_id=user.id, action="member.joined",
                      target_type="sso_connection", target_id=c.id, data={"role_id": role_id, "method": "sso"}))


def _membership(db: Session, org_id: str, user_id: str) -> Membership | None:
    return db.scalar(select(Membership).where(Membership.organization_id == org_id, Membership.user_id == user_id))


def _check_active(db: Session, org_id: str, user: User) -> None:
    if user.disabled_at:
        raise SsoError("refused", "This account is disabled.")
    if db.scalar(select(ScimUser.id).where(ScimUser.organization_id == org_id, ScimUser.user_id == user.id,
                                           ScimUser.active.is_(False))):
        raise SsoError("removed", "The identity provider deactivated this person through provisioning.")
